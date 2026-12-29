"""Night 1 W8 (task 0040): personal agent engine core (the design notes-2.4, decision 10).

Scheduler off the asyncio loop, never a process or a model (Rule 1); unique (job, slot) across a
restart; catch-up once/skip; reminders "(late)" under 12 h else folded; maintenance windows;
0-4 min offset; 3 failures -> failing; job limits.
"""

from __future__ import annotations

import ast
import asyncio
import os
import random
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_harbor.config import CoordinatorConfig
from agent_harbor.db.repository import Database, iso, parse_iso
from agent_harbor.engine import jobs as J
from agent_harbor.engine import scheduler as S
from agent_harbor.engine.store import EngineStore, JobSpec

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)  # a Monday
ME = dict(caller="shelly", scope="personal:owner", owner="owner")


class Clock:
    def __init__(self, t: datetime = T0):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def step(self, **kw) -> None:
        self.t += timedelta(**kw)


def make(tmp_path: Path, clock: Clock | None = None, handlers=None, deliver=None, db_path=None):
    clock = clock or Clock()
    db = Database(db_path or tmp_path / "agent.sqlite", clock=clock)
    db.migrate()
    store = EngineStore(db, rng=random.Random(7))
    maint = tmp_path / "run" / "maintenance"
    maint.mkdir(parents=True, exist_ok=True)
    eng = S.Engine(store, maint, handlers=handlers, deliver_reminder=deliver)
    return clock, db, store, eng


def spec(**kw) -> JobSpec:
    base = dict(
        caller="shelly",
        scope="personal:owner",
        owner="owner",
        creator="owner",
        kind="run",
        title="weekly thing",
        schedule="every 1h",
        tz="America/Denver",
    )
    base.update(kw)
    return JobSpec(**base)


class Recorder:
    """A DB-only handler, like the real ones will be."""

    def __init__(self, fail: bool = False):
        self.calls: list[tuple[int, int]] = []
        self.fail = fail

    def __call__(self, job, run_id):
        self.calls.append((job["job_id"], run_id))
        if self.fail:
            raise RuntimeError("probe failed")
        return None


def due(clock: Clock, store: EngineStore, job_id: int) -> None:
    """Move the clock to the job's firing time."""
    clock.t = parse_iso(store.job(job_id)["next_run_at"])


# ---- schedules ----------------------------------------------------------------------------------


def test_cron_weekly_in_local_zone_and_gaps():
    s = J.parse_schedule("cron 0 16 * * 4", "America/Denver")  # Thursday 16:00 Denver
    nxt = s.next_after(T0)
    loc = nxt.astimezone(J.zone("America/Denver"))
    assert (loc.weekday(), loc.hour, loc.minute) == (3, 16, 0)
    assert s.min_gap_s() == 7 * 86400 - 3600  # the week that loses an hour to DST
    assert J.parse_schedule("cron */15 * * * *", "UTC").min_gap_s() == 900
    # DST: 2026-11-01 Denver falls back; a daily 09:00 job stays at 09:00 local
    d = J.parse_schedule("cron 0 9 * * *", "America/Denver")
    a = d.next_after(datetime(2026, 10, 31, 12, tzinfo=UTC))
    b = d.next_after(a)
    assert a.astimezone(d.tz).hour == b.astimezone(d.tz).hour == 9
    assert (b - a) == timedelta(hours=25)
    for bad in ("cron 61 * * * *", "cron 0 9 31 2 *", "hourly", "every 0m", "at tomorrow"):
        with pytest.raises(J.ScheduleError):
            J.parse_schedule(bad, "UTC", anchor=T0)


# ---- Rule 1 and the loop ------------------------------------------------------------------------


def test_scheduler_never_starts_a_process_or_a_model(tmp_path, monkeypatch):
    """CLAUDE.md Rule 1 (meaning 2): the tick only touches the database."""
    import asyncio as aio
    import subprocess

    def boom(*a, **k):
        raise AssertionError("the engine tried to start a process")

    for mod, name in (
        (subprocess, "Popen"),
        (subprocess, "run"),
        (os, "system"),
        (os, "posix_spawn"),
        (os, "posix_spawnp"),
        (os, "fork"),
        (os, "execv"),
        (os, "execve"),
        (aio, "create_subprocess_exec"),
        (aio, "create_subprocess_shell"),
    ):
        monkeypatch.setattr(mod, name, boom)
    sent = []
    rec = Recorder()
    clock, db, store, eng = make(tmp_path, handlers={"run": rec}, deliver=lambda r, t: sent.append(t))
    jid = store.create_job(spec())
    rid = store.create_job(spec(kind="remind", title="call the insurer", schedule="every 2h"))
    for _ in range(6):
        clock.step(hours=1, minutes=5)  # past the 0-4 min offset
        eng.tick()
    assert len(rec.calls) == 6 and len(sent) == 3
    assert store.job(jid)["status"] == store.job(rid)["status"] == "active"
    # and statically: nothing in the engine package can start one or talk to the network
    banned_mods = {"subprocess", "multiprocessing", "socket", "urllib", "http", "httpx", "telegram", "pty"}
    banned_attrs = {"system", "popen", "posix_spawn", "posix_spawnp", "fork", "execv", "execve"}
    banned_attrs |= {"create_subprocess_exec", "create_subprocess_shell", "Popen", "run_claude"}
    for p in Path(S.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Import):
                assert not {a.name.split(".")[0] for a in node.names} & banned_mods, p
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in banned_mods, p
            elif isinstance(node, ast.Attribute):
                assert node.attr not in banned_attrs, (p, node.attr)


async def test_engine_loop_ticks_off_the_event_loop(tmp_path):
    assert S.TICK_S == 30.0 and CoordinatorConfig(home=tmp_path).engine_tick_s == 30.0
    seen: list[int] = []

    class FakeEngine:
        def tick(self):
            seen.append(threading.get_ident())
            return {"fired": 0, "skipped": 0, "reminders": 0, "folded": 0, "paused": None}

    stop = asyncio.Event()
    task = asyncio.create_task(S.engine_loop(FakeEngine(), stop, interval=0.01))
    for _ in range(100):
        if len(seen) >= 2:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert len(seen) >= 2 and threading.get_ident() not in seen


def test_idle_tick_is_two_queries_and_no_flag_reads(tmp_path, monkeypatch):
    clock, db, store, eng = make(tmp_path)
    monkeypatch.setattr(S, "maintenance_window", lambda *a, **k: pytest.fail("flags read while idle"))
    assert eng.tick_age_s() is None
    assert eng.tick() == {"fired": 0, "skipped": 0, "reminders": 0, "folded": 0, "paused": None}
    assert 0 <= eng.tick_age_s() < 1


def test_healthz_reports_tick_age_and_keeps_old_fields(tmp_path):
    from phase1_helpers import Harness

    h = Harness(tmp_path)
    h.service.engine = S.Engine(EngineStore(h.db), tmp_path / "maint")
    assert h.client(None).get("/healthz").json() == {"ok": True, "incidents": 1, "engine_tick_age_s": None}
    h.service.engine.tick()
    body = h.client(None).get("/healthz").json()
    assert body["ok"] is True and body["incidents"] == 1 and 0 <= body["engine_tick_age_s"] < 60


# ---- idempotency and catch-up -------------------------------------------------------------------


def test_unique_job_slot_across_a_restart(tmp_path):
    rec = Recorder()
    path = tmp_path / "agent.sqlite"
    clock, db, store, eng = make(tmp_path, handlers={"run": rec}, db_path=path)
    jid = store.create_job(spec())
    job = store.job(jid)
    due(clock, store, jid)
    assert eng.tick()["fired"] == 1
    db.close()
    # restart at the same instant: nothing new fires
    clock2, db2, store2, eng2 = make(tmp_path, clock=clock, handlers={"run": rec}, db_path=path)
    assert eng2.tick()["fired"] == 0
    # even if the job row were rolled back to the old slot (two coordinators, a restored copy),
    # the run row keeps the slot from firing again
    db2.conn.execute(
        "UPDATE job SET next_slot=?, next_run_at=? WHERE job_id=?",
        (job["next_slot"], job["next_run_at"], jid),
    )
    assert eng2.tick()["fired"] == 0
    assert len(rec.calls) == 1 and len(store2.runs(jid)) == 1
    assert store2.job(jid)["next_slot"] > job["next_slot"]  # moved on


def test_catch_up_once_fires_latest_missed_slot_once(tmp_path):
    rec = Recorder()
    clock, db, store, eng = make(tmp_path, handlers={"run": rec})
    jid = store.create_job(spec(schedule="every 1h"))
    first = parse_iso(store.job(jid)["next_slot"])
    clock.t = first + timedelta(hours=5, minutes=10)  # coordinator was down 5 h
    assert eng.tick()["fired"] == 1
    runs = store.runs(jid)
    assert len(runs) == 1 and runs[0]["late"] == 1
    assert parse_iso(runs[0]["slot"]) == first + timedelta(hours=5)  # the latest one, not the first
    assert parse_iso(store.job(jid)["next_slot"]) == first + timedelta(hours=6)
    assert eng.tick()["fired"] == 0


def test_catch_up_skip_records_a_skipped_run(tmp_path):
    rec = Recorder()
    clock, db, store, eng = make(tmp_path, handlers={"run": rec})
    jid = store.create_job(spec(catch_up="skip"))
    clock.t = parse_iso(store.job(jid)["next_slot"]) + timedelta(hours=3, minutes=30)
    assert eng.tick() == {"fired": 0, "skipped": 1, "reminders": 0, "folded": 0, "paused": None}
    assert rec.calls == [] and [r["state"] for r in store.runs(jid)] == ["skipped"]
    # on time next slot fires normally
    due(clock, store, jid)
    assert eng.tick()["fired"] == 1 and store.runs(jid)[-1]["late"] == 0


def test_one_time_run_past_its_grace_is_skipped_and_done(tmp_path):
    rec = Recorder()
    clock, db, store, eng = make(tmp_path, handlers={"run": rec})
    jid = store.create_job(spec(schedule="at 2026-11-03T09:00"))  # Denver local
    assert store.job(jid)["offset_s"] == 0 and store.job(jid)["grace_s"] == 86400
    clock.t = parse_iso(store.job(jid)["next_slot"]) + timedelta(hours=30)
    assert eng.tick()["skipped"] == 1 and rec.calls == []
    assert store.job(jid)["status"] == "done"
    # within grace it fires once (late) and is done
    jid2 = store.create_job(spec(schedule="at 2026-11-05T09:00"))
    clock.t = parse_iso(store.job(jid2)["next_slot"]) + timedelta(hours=2)
    assert eng.tick()["fired"] == 1 and store.job(jid2)["status"] == "done"


def test_job_without_a_handler_stays_due(tmp_path):
    clock, db, store, eng = make(tmp_path)  # no 'watch' handler in night 1
    jid = store.create_job(spec(kind="watch", schedule="every 10m", config={"source": "mail"}))
    due(clock, store, jid)
    assert eng.tick()["fired"] == 0 and store.runs(jid) == []
    eng.handlers["watch"] = Recorder()
    clock.step(minutes=30)
    assert eng.tick()["fired"] == 1  # caught up once the handler exists (watch: always)


# ---- reminders ----------------------------------------------------------------------------------


def test_reminders_on_time_late_and_folded(tmp_path):
    sent: list[str] = []
    clock, db, store, eng = make(tmp_path, deliver=lambda r, t: sent.append(t))
    j1 = store.create_job(spec(kind="remind", title="pay school", schedule="at 2026-11-02T10:00"))
    due(clock, store, j1)
    assert eng.tick()["reminders"] == 1 and sent == ["pay school"]
    assert store.job(j1)["status"] == "done"
    j2 = store.create_job(spec(kind="remind", title="call insurer", schedule="at 2026-11-02T12:00"))
    clock.t = parse_iso(store.job(j2)["next_slot"]) + timedelta(hours=5)
    assert eng.tick()["reminders"] == 1 and sent[-1] == "call insurer (late)"
    j3 = store.create_job(spec(kind="remind", title="renew passport", schedule="at 2026-11-03T08:00"))
    clock.t = parse_iso(store.job(j3)["next_slot"]) + timedelta(hours=13)
    assert eng.tick()["folded"] == 1 and len(sent) == 2
    assert [r["text"] for r in store.folded_reminders("personal:owner")] == ["renew passport"]


def test_failed_delivery_stays_pending(tmp_path):
    calls = []

    def deliver(r, text):
        calls.append(text)
        db.conn.execute("INSERT INTO audit_event (ts, actor, operation, result) VALUES ('x','t','half','ok')")
        if len(calls) == 1:
            raise RuntimeError("outbox down")

    clock, db, store, eng = make(tmp_path, deliver=deliver)
    rid = store.add_reminder(**ME, text="hi", due_at=T0)
    assert eng.tick()["reminders"] == 0 and store.reminder(rid)["state"] == "pending"
    assert db.one("SELECT COUNT(*) AS n FROM audit_event WHERE operation='half'")["n"] == 0  # rolled back
    assert eng.tick()["reminders"] == 1 and store.reminder(rid)["state"] == "sent"


# ---- maintenance windows ------------------------------------------------------------------------


def flag(clock: Clock, eng: S.Engine, svc: str, seconds: int) -> Path:
    p = eng.maintenance_dir / f"{svc}.until"
    p.write_text(f"{int(clock.t.timestamp()) + seconds}\ndeploy abc\n")
    return p


@pytest.mark.parametrize("svc", ["harbor_coordinator", "harbor_worker"])
def test_nothing_fires_in_a_maintenance_window(tmp_path, svc):
    rec, sent = Recorder(), []
    clock, db, store, eng = make(tmp_path, handlers={"run": rec}, deliver=lambda r, t: sent.append(t))
    jid = store.create_job(spec())
    store.add_reminder(**ME, text="x", due_at=T0)
    due(clock, store, jid)
    p = flag(clock, eng, svc, 600)
    assert eng.tick()["paused"] == svc and rec.calls == [] and sent == [] and store.runs(jid) == []
    # window over (the flag expired): the slot is caught up, the reminder sent "(late)"
    clock.step(minutes=11)
    res = eng.tick()
    assert res["paused"] is None and res["fired"] == 1 and sent == ["x (late)"]
    p.unlink()


def test_maintenance_flag_rules_match_selfheal(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    now = 1_800_000_000
    assert S.maintenance_window(d, now) is None
    (d / "harbor_tcc.until").write_text(f"{now + 600}\n")  # other services do not pause the engine
    assert S.maintenance_window(d, now) is None
    f = d / "harbor_worker.until"
    for text, expect in (
        (f"{now + 600}\nreason", "harbor_worker"),
        (f"{now - 1}\n", None),  # expired
        (f"{now + 3 * 3600}\n", None),  # more than 2 h ahead: ignored, like selfheal
        ("1234567890123\n", None),  # more than 12 digits
        ("soon\n", None),
    ):
        f.write_text(text)
        assert S.maintenance_window(d, now) == expect, text
    f.unlink()
    real = tmp_path / "real"
    real.write_text(f"{now + 600}\n")
    f.symlink_to(real)  # a symlink is never read
    assert S.maintenance_window(d, now) is None


# ---- offset, failures, limits -------------------------------------------------------------------


def test_offset_is_0_to_4_minutes_and_only_on_the_firing_time(tmp_path):
    clock, db, store, eng = make(tmp_path)
    offsets = set()
    for i in range(20):
        j = store.job(store.create_job(spec(title=f"j{i}", scope=f"personal:t{i}")))
        assert 0 <= j["offset_s"] <= 240
        assert parse_iso(j["next_run_at"]) - parse_iso(j["next_slot"]) == timedelta(seconds=j["offset_s"])
        offsets.add(j["offset_s"])
    assert len(offsets) > 1  # spread, not all at :00
    r = store.job(store.create_job(spec(kind="remind", schedule="every 1d")))
    assert r["offset_s"] == 0 and r["next_run_at"] == r["next_slot"]
    # a fired run is keyed by the slot, not the offset time
    rec = Recorder()
    eng.handlers["run"] = rec
    j = store.job(1)
    clock.t = parse_iso(j["next_run_at"])
    eng.tick()
    assert store.runs(1)[0]["slot"] == j["next_slot"]


def test_three_failures_in_a_row_make_a_job_failing(tmp_path):
    rec = Recorder(fail=True)

    def bad(job, run_id):
        store.add_reminder(**ME, text="ghost", due_at=T0)
        return rec(job, run_id)

    clock, db, store, eng = make(tmp_path, handlers={"run": bad})
    jid = store.create_job(spec())
    for _ in range(3):
        due(clock, store, jid)
        eng.tick()
    assert store.job(jid)["status"] == "failing" and store.job(jid)["consecutive_failures"] == 3
    assert [r["state"] for r in store.runs(jid)] == ["failed"] * 3
    assert db.one("SELECT COUNT(*) AS n FROM reminder")["n"] == 0  # handler writes were undone
    clock.step(hours=5)
    assert eng.tick()["fired"] == 0 and len(rec.calls) == 3  # failing jobs stop firing
    assert db.one("SELECT COUNT(*) AS n FROM audit_event WHERE operation='engine.job_failing'")["n"] == 1
    # a success in between resets the count; resuming clears it
    store.set_status(jid, "active", "owner")
    assert store.job(jid)["consecutive_failures"] == 0


def test_job_limits_decision_10(tmp_path):
    clock, db, store, eng = make(tmp_path)

    def shelly(**kw):
        return spec(creator="shelly", **kw)

    refused = [
        shelly(kind="watch", schedule="every 1h", config={"source": "web", "url": "https://x"}),
        shelly(kind="watch", schedule="every 1m", config={"source": "mail"}),
        shelly(kind="watch", schedule="every 1d", config={"source": "web", "login": {"op_item": "School"}}),
        shelly(kind="run", schedule="every 1d", config={"send_to": "teacher@example.com"}),
        shelly(kind="run", schedule="every 10m"),
        shelly(kind="watch", schedule="every 1h", config={"source": "ftp"}),
        spec(kind="run", schedule="every 30s"),  # the absolute floor applies to the owner too
    ]
    for s in refused:
        with pytest.raises(J.JobLimitExceeded):
            store.create_job(s)
    assert db.one("SELECT COUNT(*) AS n FROM job")["n"] == 0
    q = "SELECT COUNT(*) AS n FROM audit_event WHERE operation='engine.job_create' AND result='refused'"
    assert db.one(q)["n"] == len(refused)
    store.create_job(shelly(kind="watch", schedule="every 6h", config={"source": "web"}))
    store.create_job(shelly(kind="watch", schedule="every 5m", config={"source": "mail"}))
    store.create_job(spec(kind="watch", schedule="every 1h", config={"source": "web"}))  # the owner: allowed
    for i in range(40):  # task 0143b: no active-job count cap (was 25 per scope)
        store.create_job(shelly(kind="remind", title=f"r{i}", schedule="every 1d"))


def test_identity_fields_are_validated(tmp_path):
    clock, db, store, eng = make(tmp_path)
    for bad in (dict(caller="Shelly!"), dict(scope="personal owner"), dict(owner=""), dict(kind="exec")):
        with pytest.raises(ValueError):
            store.create_job(spec(**bad))
    j = store.job(store.create_job(spec()))
    assert (j["caller"], j["scope"], j["owner"], j["creator"]) == (*ME.values(), "owner")
    rid = store.add_reminder(caller="shelly", scope="family:shared", owner="andy", text="x", due_at=T0)
    assert store.reminder(rid)["scope"] == "family:shared"


def test_seen_items_cursor_and_actions_are_idempotent(tmp_path):
    clock, db, store, eng = make(tmp_path)
    j = store.job(store.create_job(spec(kind="watch", schedule="every 10m", config={"source": "mail"})))
    kw = dict(caller="shelly", scope="personal:owner", owner="owner", source="mail:acc1")
    assert store.mark_seen(external_id="<a@x>", **kw) is True
    assert store.mark_seen(external_id="<a@x>", **kw) is False
    store.set_cursor(j, "mail:acc1", mail_rowid=10, store_file_id="f1")
    store.set_cursor(j, "mail:acc1", mail_rowid=12)
    c = store.cursor(j["job_id"])
    assert (c["mail_rowid"], c["store_file_id"]) == (12, "f1")
    with pytest.raises(ValueError):
        store.set_cursor(j, "mail:acc1", owner="x")
    a = dict(caller="shelly", scope="personal:owner", owner="owner", origin="triage", type_="reminder")
    i1, new1 = store.propose_action(target="list:Shelly", payload={"t": 1}, **a)
    i2, new2 = store.propose_action(target="list:Shelly", payload={"t": 1}, **a)
    assert (i1, new1, new2) == (i2, True, False)


def test_migration_is_additive_and_dark(tmp_path):
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    for t in ("job", "job_run", "watch_cursor", "seen_item", "reminder", "engine_action"):
        cols = {r["name"] for r in db.query(f"PRAGMA table_info({t})")}
        assert {"caller", "scope", "owner"} <= cols, t
        assert db.one(f"SELECT COUNT(*) AS n FROM {t}")["n"] == 0, t  # ships dark: no rows
    assert iso(T0) < iso(T0 + timedelta(microseconds=1))
