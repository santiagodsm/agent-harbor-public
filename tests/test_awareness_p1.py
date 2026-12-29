"""Task 0077 (P1 foundation of the awareness night): schemas, contracts, kill switches, the model
policy and the preview mechanism (handoff 2026-10-28 sections 7, 10, 11, 18)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import sys
import types
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from awareness_helpers import calls, fake_harbor_mac
from phase1_helpers import MINI_TOKEN, Harness

from agent_harbor.awareness import attention as AT
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import models as M
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import settings as S
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.awareness import switches as SW
from agent_harbor.db import repository as R
from agent_harbor.db.repository import Database, migration_files
from agent_harbor.engine import budget as B
from agent_harbor.engine import ops as O
from agent_harbor.worker import mac_read as MR
from agent_harbor.worker import preview_runner as PR

ROOT = Path(__file__).resolve().parents[1]
NEW_TABLES = (
    "memory_item",
    "memory_event",
    "instruction",
    "setting",
    "setting_change",
    "data_map",
    "signal",
    "attention_weight",
    "calendar_class",
    "calendar_period",
    "tracker",
    "tracker_entry",
    "tracker_event",
)
# bd05be9's budget.record statement, verbatim (the code installed on the mini before this night)
OLD_USAGE_INSERT = (
    "INSERT OR IGNORE INTO engine_usage (caller, scope, owner, day, kind, job_id, run_id, task_id,"
    " cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
)


def _db(tmp_path: Path, name: str = "a.sqlite") -> Database:
    db = Database(tmp_path / name)
    db.migrate()
    return db


# ---- 1. migrations ---------------------------------------------------------------------------------


def test_migrations_apply_on_a_schema_26_copy_and_keep_every_usage_row(tmp_path, monkeypatch):
    every = migration_files()[:35]  # that night's files; 0099's 36-48 are tested in test_n0_foundation
    assert [v for v, _, _ in every][-9:] == list(range(27, 36))
    monkeypatch.setattr(R, "migration_files", lambda: every[:26])
    db = Database(tmp_path / "live.sqlite")
    db.migrate()
    assert db.schema_version() == 26
    now = db.now()
    for i, kind in enumerate(("triage_mail", "triage_web", "profile_learn")):
        db.conn.execute(
            OLD_USAGE_INSERT,
            ("shelly", "personal", "owner", "2026-10-28", kind, None, None, None, 0.1 * (i + 1), now),
        )
    db.close()
    # the deploy's way: a copy of the live file, then the new code migrates it
    copy = tmp_path / "copy.sqlite"
    src = sqlite3.connect(tmp_path / "live.sqlite")
    dst = sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    dst.close()
    monkeypatch.setattr(R, "migration_files", lambda: every)
    db = Database(copy)
    assert db.migrate() == list(range(27, 36))
    assert db.schema_version() == 35 == len(every)
    rows = db.query("SELECT kind, cost_usd, model FROM engine_usage ORDER BY usage_id")
    assert [(r["kind"], round(r["cost_usd"], 2), r["model"]) for r in rows] == [
        ("triage_mail", 0.1, None),
        ("triage_web", 0.2, None),
        ("profile_learn", 0.3, None),
    ]
    cols = [r[1] for r in db.query("PRAGMA table_info(engine_usage)")]
    assert cols[-1] == "model"
    assert db.query("PRAGMA foreign_key_check") == []
    assert db.migrate() == []  # nothing applied twice


def test_every_new_table_has_person_and_scope_and_is_empty(tmp_path):
    db = _db(tmp_path)
    for t in NEW_TABLES:
        cols = {r[1] for r in db.query(f"PRAGMA table_info({t})")}
        assert {"person", "scope"} <= cols, t
        # round 1 ships every file: tables of unshipped packages are empty and nothing writes them
        assert db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t
    for t in ("signal", "tracker"):  # the engine pattern's caller / owner
        assert {"caller", "owner"} <= {r[1] for r in db.query(f"PRAGMA table_info({t})")}


def test_memory_fts_follows_inserts_updates_and_deletes(tmp_path):
    db = _db(tmp_path)
    now = db.now()
    with db.tx() as c:
        c.execute(
            "INSERT INTO memory_item (person, scope, kind, subject, aliases, text, trust, source_kind,"
            " created_by, created_at, updated_at) VALUES ('p1','personal:p1','vocabulary','the T9',"
            " '[\"HomeData\"]','the external drive with documents','stated','chat','telegram:1',?,?)",
            (now, now),
        )

    def hits(q):
        return [r[0] for r in db.query("SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?", (q,))]

    assert hits("drive") == [1] and hits("HomeData") == [1]
    with db.tx() as c:
        c.execute("UPDATE memory_item SET text='the big disk' WHERE memory_id=1")
    assert hits("drive") == [] and hits("disk") == [1]
    with db.tx() as c:
        c.execute("UPDATE memory_item SET use_count = use_count + 1 WHERE memory_id=1")  # no re-index
    assert hits("disk") == [1]
    with db.tx() as c:
        c.execute("DELETE FROM memory_item WHERE memory_id=1")
    assert hits("disk") == [] and hits("HomeData") == []


def test_old_engine_usage_inserts_work_and_new_kinds_and_model_are_accepted(tmp_path):
    db = _db(tmp_path)
    now = db.now()
    with db.tx() as c:
        c.execute(
            OLD_USAGE_INSERT,
            ("shelly", "personal", "owner", "2026-10-28", "triage_mail", None, None, None, 0.02, now),
        )
    for kind in B.KINDS:
        assert B.record(
            db,
            caller="shelly",
            scope="personal:p1",
            owner="p1",
            kind=kind,
            job_id=None,
            run_id=None,
            task_id=None,
            cost=0.01,
            model="opus",
        )
    assert B.record(
        db,
        caller="s",
        scope="personal:p1",
        owner="p1",
        kind="learn",
        job_id=None,
        run_id=None,
        task_id=None,
        cost=0.0,
        model="haiku",
    )  # recorded, model unknown
    models = [r[0] for r in db.query("SELECT model FROM engine_usage ORDER BY usage_id")]
    assert models[0] is None and models[1:-1] == ["opus"] * len(B.KINDS) and models[-1] is None
    with pytest.raises(sqlite3.IntegrityError):
        with db.tx() as c:
            c.execute(
                OLD_USAGE_INSERT.replace("OR IGNORE ", ""),
                ("s", "p", "o", "d", "file_enrich", None, None, None, 0, now),
            )


# ---- 2. model policy -------------------------------------------------------------------------------


def test_model_for_order_and_refusals(caplog):
    assert set(M.ROLES) == {
        "triage_mail",
        "triage_web",
        "file_enrich",
        "morning_brief",
        "week_brief",
        "tracker_classify",
        "tracker_note",
        "tracker_resolve",
        "data_map",
        "calendar_classify",
        "learn",
        "consolidate",
        "profile_learn",
        "chat",
        "memory_backfill",  # A1 (task 0078): Sonnet backfill candidates
        *("replan_diagnose", "job_repair", "triage_text", "school_extract", "school_brief"),  # 0099
        *("travel_extract", "subscription_extract"),  # task 0099 (N0)
        *("chat_fast", "chat_hard"),  # task 0135 (WP6): the chat lane's API fast path
    }
    env = {"HARBOR_ENGINE_TRIAGE_MODEL": "opus"}
    assert M.model_for("triage_mail", {}, {}) == "sonnet"
    assert M.model_for("triage_mail", {}, env) == "opus"  # env over default
    assert M.model_for("triage_mail", {}, env, job={"model": "sonnet"}) == "sonnet"  # job over env
    assert M.model_for("triage_mail", {"models.triage_mail": "opus"}, {}, job={"model": "sonnet"}) == "opus"
    assert M.model_for("triage_mail", {"models.triage_mail": '"opus"'}, {}) == "opus"  # JSON-stored
    caplog.set_level(logging.WARNING, logger="agent_harbor.awareness.models")
    for kw in (
        dict(settings={"models.triage_mail": "haiku"}, env=env),
        dict(settings={}, env={"HARBOR_MODEL_TRIAGE_MAIL": "claude-haiku-4"}),
        dict(settings={}, env={"HARBOR_ENGINE_TRIAGE_MODEL": "haiku"}),
        dict(settings={}, env=env, job={"model": "haiku"}),
        dict(settings={"models.triage_mail": "local"}, env={}),
        dict(settings={"models.triage_mail": 3}, env={}),
    ):
        assert M.model_for("triage_mail", **kw) == "sonnet"  # refused -> the DEFAULT, not the next source
    refusals = [r for r in caplog.records if M.REFUSED_MARK in r.getMessage()]
    assert len(refusals) == 6
    assert M.model_for("learn", {"models.learn": "haiku"}, {}) == "opus"
    assert M.check_lease_model("haiku", "chat") == "opus"
    assert M.check_lease_model(None, "triage_web") == "sonnet"
    assert M.check_lease_model("opus", "triage_web") == "opus"
    with pytest.raises(KeyError):
        M.model_for("work_digest")


def test_triage_lease_carries_the_policy_model_and_a_setting_wins(tmp_path):
    from test_email_path import _register, _setup

    from agent_harbor.worker import engine_email as W

    h, store, jid, eng = _setup(tmp_path)
    h.clock.advance(600)
    assert eng.tick()["fired"] == 1
    c = _register(h, {W.ENGINE_CAPABILITY: True})
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["engine"]["model"] == "sonnet"
    # a models.triage_mail setting (A4a writes these rows after his tap) wins; Haiku is refused
    with h.db.tx() as cx:
        cx.execute(
            "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
            " VALUES ('owner', 'personal:owner', 'models.triage_mail', '\"opus\"', 1, 1, ?)",
            (h.db.now(),),
        )
    with h.db.tx() as cx:
        from agent_harbor.engine.email_path import engine_lease

        t = cx.execute("SELECT * FROM task WHERE task_id=?", (lease["task_id"],)).fetchone()
        assert engine_lease(cx, t)["model"] == "opus"
        cx.execute("UPDATE setting SET value='\"haiku\"'")
        assert engine_lease(cx, t)["model"] == "sonnet"


def test_worker_rechecks_the_model_before_claude(tmp_path):
    from agent_harbor.engine import triage as T
    from agent_harbor.worker import runner_claude as RC
    from agent_harbor.worker.settings import WorkerConfig

    cmd = RC.build_command(WorkerConfig(model="haiku"), "hi", None, "brief")
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert (
        T.build_command("/x/claude", M.check_lease_model("haiku", "triage_mail"))[
            T.build_command("/x/claude", "sonnet").index("--model") + 1
        ]
        == "sonnet"
    )


def test_enrich_requests_go_through_the_policy(monkeypatch):
    from agent_harbor.files.lanes import runner as LR

    monkeypatch.delenv("HARBOR_MODEL_FILE_ENRICH", raising=False)
    assert LR.enrich_model() == "sonnet"
    monkeypatch.setenv("HARBOR_MODEL_FILE_ENRICH", "opus")
    assert LR.enrich_model() == "opus"
    monkeypatch.setenv("HARBOR_MODEL_FILE_ENRICH", "haiku")
    assert LR.enrich_model() == "sonnet"


def test_profile_lease_defaults_to_opus_per_design_8a(tmp_path):
    from agent_harbor.engine import profile_path as PP

    db = _db(tmp_path)
    with db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES ('p1', ?)", (db.now(),))
    job = {
        "status": "active",
        "owner": "p1",
        "scope": "personal:p1",
        "config": json.dumps({"model": "haiku"}),
        "job_id": None,
        "caller": "shelly",
    }
    et = {"job_id": None, "run_id": None}
    with db.tx() as c:
        assert PP.style_lease(c, et, job)["model"] == "opus"  # job config Haiku refused -> default
        job["config"] = json.dumps({"model": "sonnet"})
        assert PP.style_lease(c, et, job)["model"] == "sonnet"


# ---- 3. budget -------------------------------------------------------------------------------------


def test_no_daily_run_or_usd_cap(tmp_path):
    """Task 0143b: the 80-run / USD 10 daily engine cap is gone; the counts stay informational."""
    from agent_harbor.config import CoordinatorConfig

    assert not hasattr(B, "CAP_RUNS") and not hasattr(CoordinatorConfig(), "engine_budget_runs")
    B.configure("UTC")
    db = _db(tmp_path)
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    day = B.local_day(now)
    with db.tx() as c:
        for _ in range(200):
            c.execute(
                OLD_USAGE_INSERT, ("s", "personal:p1", "p1", day, "learn", None, None, None, 1.0, db.now())
            )
    a = B.model_allowed(db, "p1", now)
    assert a["model_ok"] is True and a["runs"] == 200 and "cap_runs" not in a


# ---- 4. kill switches ------------------------------------------------------------------------------


def _bump(p: Path) -> None:
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def test_switches_missing_false_unreadable_and_symlink(tmp_path, caplog):
    p = tmp_path / "config" / "awareness.json"
    sw = SW.Switches(p)
    # review round 1 (finding 3): missing file = the eight outside-reaching features off
    st = sw.states()
    assert set(st) == set(SW.KEYS)
    assert {k for k, v in st.items() if not v} == set(SW.FAIL_CLOSED)
    assert st["brief"] and st["summaries"] and st["consolidate"]
    p.parent.mkdir()
    p.write_text(json.dumps({"summaries": False, "brief": True, "learn": "false"}))
    assert sw.enabled("summaries") is False and sw.enabled("brief") and sw.enabled("learn")
    p.write_text(json.dumps({"summaries": True, "trackers": False}))
    _bump(p)
    assert sw.enabled("summaries") and not sw.enabled("trackers")  # the next call sees the edit
    caplog.set_level(logging.WARNING, logger="agent_harbor.awareness.switches")
    p.write_text("{not json")
    _bump(p)
    st = sw.states()  # unreadable: the eight fail closed, the default-on three stay on
    assert {k for k, v in st.items() if not v} == set(SW.FAIL_CLOSED)
    assert sum("unreadable" in r.getMessage() for r in caplog.records) == 1
    sw.states()
    assert sum("unreadable" in r.getMessage() for r in caplog.records) == 1  # one line per change
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"brief": False}))
    p.unlink()
    p.symlink_to(real)
    assert sw.enabled("brief") is True and sw.enabled("trackers") is False
    assert any("symlink" in r.getMessage() for r in caplog.records)
    p.unlink()
    p.write_text(json.dumps({"brief": False}))
    p.chmod(0)
    try:
        if os.access(p, os.R_OK):  # running as root: permissions do not apply
            pytest.skip("file readable despite mode 000")
        _bump(p)
        assert sw.enabled("brief") is True and sw.enabled("learn") is False
    finally:
        p.chmod(stat.S_IRUSR | stat.S_IWUSR)
    with pytest.raises(KeyError):
        sw.enabled("no_such_feature")


def test_switch_file_created_once_at_startup_fail_closed(tmp_path):
    """Review round 1, finding 3: the coordinator creates the file (0600, O_EXCL) and never
    overwrites it; a failed creation leaves the eight off."""
    p = tmp_path / "config" / "awareness.json"
    assert SW.ensure_file(p) is True
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert json.loads(p.read_text()) == {k: False for k in SW.FAIL_CLOSED}
    sw = SW.Switches(p)
    assert {k for k, v in sw.states().items() if not v} == set(SW.FAIL_CLOSED)
    p.write_text(json.dumps({"learn": True}))
    assert SW.ensure_file(p) is False and json.loads(p.read_text()) == {"learn": True}  # never overwritten
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / "config" / "link.json"
    link.symlink_to(real)
    assert SW.ensure_file(link) is False and real.read_text() == "{}"
    blocked = tmp_path / "ro"
    blocked.mkdir(mode=0o500)
    try:
        if not os.access(blocked, os.W_OK):
            assert SW.ensure_file(blocked / "awareness.json") is False
            assert SW.Switches(blocked / "awareness.json").enabled("attention_delivery") is False
    finally:
        blocked.chmod(0o700)


def test_switch_path_follows_env(tmp_path):
    assert SW.default_path({"HARBOR_AWARENESS_SWITCHES": str(tmp_path / "x.json")}) == tmp_path / "x.json"
    assert SW.default_path({"HARBOR_HOME": str(tmp_path)}) == tmp_path / "config" / "awareness.json"


# ---- 5. settings, attention, memory contracts --------------------------------------------------------


def test_settings_registry_and_effective(tmp_path):
    for key in (
        "agent.mini-worker.name",
        "agent.macbook-worker.emoji",
        "coordinator.name",
        "tone",
        "language",
        "timezone",
        "quiet_hours",
        "morning_brief.time",
        "morning_brief.mode",
        "week_brief.time",
        "weekly_review.time",
        "push.max_per_hour",
        "push.max_per_day",
        "push.pushover_copy",
        "autonomy.reminder",
        "access.drive.personal",
        "access.drive.work",
        "access.mail.accounts",
        "access.calendar.write",
        "access.reminders.write",
        "access.contacts.write",
        "tools.drive.enabled",
        "memory.auto_learn",
        *(M.setting_key(r) for r in M.ROLES),
    ):
        assert REG.lookup(key) is not None, key
    assert REG.lookup("work.lens") is None and REG.lookup("nope") is None
    assert REG.default("models.learn") == "opus" and REG.lookup("budget.runs") is None  # 0143b
    with pytest.raises(ValueError):
        REG.validate("models.triage_mail", "haiku")
    assert REG.validate("quiet_hours", "23:00-06:30") == "23:00-06:30"
    db = _db(tmp_path)
    assert S.effective(db, "p1", "personal:p1", "quiet_hours") == "22:00-07:00"
    assert S.explicit(db, "p1", "personal:p1", "quiet_hours") is None
    with db.tx() as c:
        c.execute(
            "INSERT INTO setting VALUES ('p1','personal:p1','quiet_hours','\"23:00-06:00\"',1,1,?)",
            (db.now(),),
        )
    assert S.effective(db, "p1", "personal:p1", "quiet_hours") == "23:00-06:00"
    assert S.effective(db, "p2", "personal:p2", "quiet_hours") == "22:00-07:00"  # per person
    with pytest.raises(KeyError):
        S.effective(db, "p1", "personal:p1", "work.anything")


def test_signal_submit_dedupes_per_person(tmp_path):
    db = _db(tmp_path)
    sig = AT.Signal(
        caller="shelly",
        scope="personal:p1",
        owner="p1",
        person="p1",
        source="mail",
        category="mail:bill",
        ref="seen:7",
        title="Gas bill due Friday",
        urgency="today",
        dedupe_key="mail:bill:7",
    )
    sid, created = AT.submit(db, sig)
    assert created
    assert AT.submit(db, sig) == (sid, False)
    other = AT.Signal(**{**sig.__dict__, "person": "p2", "scope": "personal:p2", "owner": "p2"})
    assert AT.submit(db, other)[1] is True  # same key, another person: its own signal
    auto = AT.Signal(**{**sig.__dict__, "dedupe_key": ""})
    a1, c1 = AT.submit(db, auto)
    assert c1 and AT.submit(db, auto) == (a1, False)
    with db.tx() as c:  # also works inside the caller's transaction
        assert AT.submit(c, sig) == (sid, False)
    assert db.one("SELECT COUNT(*) FROM signal")[0] == 3
    assert db.one("SELECT state, decision FROM signal WHERE signal_id=?", (sid,))[:] == ("new", None)
    for bad in ({"urgency": "asap"}, {"source": "sms"}, {"title": "two\nlines"}, {"person": ""}):
        with pytest.raises(ValueError):
            AT.submit(db, AT.Signal(**{**sig.__dict__, **bad}))


def test_memory_contract_is_filled_by_a1(tmp_path):
    # task 0078 (A1) filled the contract; tests/test_awareness_a1_memory.py covers it in depth
    db = _db(tmp_path)
    mid = MEM.add_fact(
        db,
        "p1",
        "personal:p1",
        "vocabulary",
        "Super",
        "Super is the grocery list",
        "stated",
        "data_map",
        "map:1",
    )
    assert isinstance(mid, int)
    assert (
        MEM.add_fact(  # a duplicate is not stored twice
            db,
            "p1",
            "personal:p1",
            "vocabulary",
            "Super",
            "Super is the grocery list",
            "stated",
            "data_map",
            "map:1",
        )
        is None
    )
    assert [d["memory_id"] for d in MEM.search(db, "p1", "personal:p1", "grocery")] == [mid]
    assert MEM.forget(db, "p1", "personal:p1", mid, actor="a", origin="chat")
    assert db.one("SELECT text FROM memory_item WHERE memory_id=?", (mid,))[0] == ""


# ---- 6. engine op stubs and the catalog --------------------------------------------------------------


def test_awareness_ops_answer_not_available_yet_and_are_not_listed(tmp_path):
    sys.path.insert(0, str(ROOT / "tools" / "engine"))
    try:
        import server as engine_server
    finally:
        sys.path.pop(0)
    expected = {
        "memory_add",
        "memory_update",
        "memory_forget",
        "memory_confirm",
        "memory_list",
        "memory_search",
        "instruction_propose",
        "instruction_list",
        "instruction_pause",
        "instruction_remove",
        "setting_propose",
        "setting_show",
        "tracker_create",
        "tracker_update",
        "tracker_pause",
        "tracker_resume",
        "tracker_archive",
        "tracker_list",
        "tracker_show",
        "tracker_refresh",
        "tracker_answer",
        "reminder_add",
        "data_map_show",
        "data_map_fix",
    }
    # task 0099 (N0) added the next night's ops outside agent_harbor.awareness (test_n0_foundation)
    assert {op for op, v in O.DELEGATED.items() if v[0].startswith("agent_harbor.awareness.")} == expected
    # ops a wave-1 package has filled (e.g. A3 instruction_*) are listed; the rest are not
    filled = {op for op in expected if O.available(op)}
    expected -= filled
    listed = {t["name"] for t in engine_server.tools()}
    assert not listed & expected and filled <= listed and "matter_create" in listed
    h = Harness(tmp_path)
    desk = h.service.engine_desk
    ctx = desk.command_context()
    for op in sorted(expected - filled):
        res = desk.call(ctx, op, {"text": "x"})
        assert res.status == "refused" and "not available yet" in res.text, op
        assert O.owner_module(op).__name__ == O.DELEGATED[op][0]
    for t in NEW_TABLES:
        assert h.db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t
    # filled by its owner module (no edit of ops.py): the desk calls the module's engine_op
    mod = O.owner_module("memory_search")
    calls_seen = []
    old = mod.AVAILABLE_OPS, mod.engine_op
    mod.AVAILABLE_OPS = frozenset({"memory_search"})
    mod.engine_op = lambda d, c, op, a: calls_seen.append((c.scope, op)) or ("1 match", {"n": 1})
    try:
        res = desk.call(ctx, "memory_search", {"query": "Andy"})
        assert res.status == "ok" and res.text == "1 match" and calls_seen == [(ctx.scope, "memory_search")]
        assert "memory_search" in {t["name"] for t in engine_server.tools()}
    finally:
        mod.AVAILABLE_OPS, mod.engine_op = old


def test_ops_enabled_per_agent_and_scope_from_the_manifest():
    pol = O._ops_policy()
    assert set(pol) >= {"memory_*", "instruction_*", "setting_*", "tracker_*", "reminder_add", "data_map_*"}
    assert O.op_enabled("memory_add", ["shelly"], "personal:owner")
    assert O.op_enabled("memory_add", ["family:andy"], "family:shared")
    assert not O.op_enabled("memory_add", ["stranger"], "personal:owner")
    assert not O.op_enabled("tracker_create", ["shelly"], "work")
    assert O.op_enabled("matter_create", ["anyone"], "anything")  # no pattern: the tool's own rule
    custom = {"memory_*": (("a",), ("s",))}
    assert O.op_enabled("memory_add", ["a"], "s", custom) and not O.op_enabled(
        "memory_add", ["b"], "s", custom
    )


# ---- 7. worker reads (mac_read) --------------------------------------------------------------------


def _ev(i, start: datetime, hours=1, cal="Home"):
    return {
        "id": f"E{i}",
        "calendar": cal,
        "calendar_id": f"C-{cal}",
        "title": f"event {i}",
        "start": start.isoformat(),
        "end": (start + timedelta(hours=hours)).isoformat(),
        "all_day": False,
        "location": "",
        "notes": "n" * 3000,
        "url": "",
        "has_attendees": False,
    }


def test_mac_read_chunks_events_and_normalizes(tmp_path):
    t0 = datetime(2026, 11, 1, 9, tzinfo=UTC)
    events = [
        _ev(1, t0),
        _ev(2, t0 + timedelta(days=30, hours=14), hours=20),
        _ev(3, t0 + timedelta(days=80)),
    ]
    d = tmp_path / "libexec"
    helper = fake_harbor_mac(
        d,
        events=events,
        calendars=[
            {
                "id": "C-Home",
                "title": "Home",
                "source": "iCloud",
                "writable": True,
                "target": "default",
                "x": 1,
            }
        ],
    )
    res = MR.cal_events(helper, t0 - timedelta(hours=1), t0 + timedelta(days=90))
    assert res.chunks == 3 and not res.truncated
    assert [e["id"] for e in res.events] == ["E1", "E2", "E3"]  # E2 crosses the border: once
    assert set(res.events[0]) == set(MR.EVENT_KEYS) and len(res.events[0]["notes"]) == 2000
    got = [c for c in calls(d) if c["argv"][:2] == ["cal", "events"]]
    assert len(got) == 3 and all(c["argv"][2:] == ["--input", "-"] for c in got)
    spans = [
        (datetime.fromisoformat(c["params"]["to"]) - datetime.fromisoformat(c["params"]["from"])).days
        for c in got
    ]
    assert max(spans) <= 31
    assert MR.cal_calendars(helper) == [
        {"id": "C-Home", "title": "Home", "source": "iCloud", "writable": True, "target": "default"}
    ]
    assert (
        MR.cal_events(helper, date(2026, 11, 1), date(2026, 11, 2), calendar="Home").events[0]["id"] == "E1"
    )
    with pytest.raises(ValueError):
        MR.cal_events(helper, t0, t0)


def test_mac_read_reminders_and_failures(tmp_path, monkeypatch):
    d = tmp_path / "libexec"
    helper = fake_harbor_mac(
        d,
        lists=[{"id": "L1", "title": "Super", "source": "iCloud", "writable": True, "target": None}],
        reminders=[
            {"id": "R1", "list": "Super", "title": "milk", "completed": False},
            {"id": "R2", "list": "Super", "title": "eggs", "completed": True},
        ],
        fail={"cal calendars": "not_authorized"},
    )
    assert [x["title"] for x in MR.rem_lists(helper)] == ["Super"]
    items, trunc = MR.rem_list(helper, "Super")
    assert [i["id"] for i in items] == ["R1"] and not trunc and set(items[0]) == set(MR.REMINDER_KEYS)
    assert [i["id"] for i in MR.rem_list(helper, "Super", include_completed=True)[0]] == ["R1", "R2"]
    assert calls(d)[-1]["params"] == {"list": "Super", "include-completed": True}
    with pytest.raises(MR.MacReadError, match="list_not_found"):
        MR.rem_list(helper, "Nope")
    with pytest.raises(MR.MacReadError, match="not_authorized"):
        MR.cal_calendars(helper)
    with pytest.raises(MR.MacReadError, match="not_installed"):
        MR.rem_lists(tmp_path / "missing")
    # every call has a timeout (20 s each in production)
    assert MR._helper(helper).timeout_s == MR.CALL_TIMEOUT_S == 20.0
    slow = fake_harbor_mac(tmp_path / "slow", sleep={"rem lists": 5})
    from agent_harbor.worker.engine_email import HarborMac

    with pytest.raises(MR.MacReadError, match="timeout"):
        MR.rem_lists(HarborMac(slow, timeout_s=0.5))


def test_coordinator_side_never_imports_mac_read():
    for sub in ("coordinator", "engine", "gateway", "awareness", "db"):
        for f in (ROOT / "src" / "agent_harbor" / sub).rglob("*.py"):
            text = f.read_text()
            assert "import mac_read" not in text and "worker.mac_read import" not in text, f


# ---- 8. hooks --------------------------------------------------------------------------------------


def test_hooks_run_on_schedule_and_honour_switches(tmp_path):
    seen: list[str] = []
    mod = types.ModuleType("aw_fake_hooks")
    for name in ("hourly", "nightly", "tick"):
        setattr(mod, name, (lambda n: lambda co, now: seen.append(n))(name))
    mod.boom = lambda co, now: 1 / 0
    sys.modules["aw_fake_hooks"] = mod
    hooks = (
        HK.Hook("h", "aw_fake_hooks", "hourly", None, every_s=3600),
        HK.Hook("n", "aw_fake_hooks", "nightly", "consolidate", daily_at="03:30"),
        HK.Hook("t", "aw_fake_hooks", "tick", "attention_delivery", every_s=60),
        HK.Hook("b", "aw_fake_hooks", "boom", None, every_s=60),
    )
    sw_file = tmp_path / "awareness.json"
    sw_file.write_text("{}")  # every hook on (a missing file keeps attention_delivery off)
    state = tmp_path / "run" / HK.STATE_FILE
    r = HK.HookRunner(state, "UTC", SW.Switches(sw_file), hooks)
    co = types.SimpleNamespace()
    t = datetime(2026, 10, 29, 3, 0, tzinfo=UTC)
    assert r.run(co, t) == ["h", "t", "b"]  # 03:00: not yet 03:30; a failing hook is logged, not raised
    assert r.run(co, t + timedelta(seconds=30)) == []
    assert r.run(co, t + timedelta(minutes=31)) == ["n", "t", "b"]
    assert r.run(co, t + timedelta(minutes=45)) == ["t", "b"]  # nightly once per day
    sw_file.write_text(json.dumps({"attention_delivery": False}))
    assert r.run(co, t + timedelta(hours=1, minutes=1)) == ["h", "b"]
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    st = json.loads(state.read_text())
    assert st["b"]["ok"] is False and st["n"]["day"] == "2026-10-29"
    # a restart reads the state: the nightly job does not run twice the same day
    r2 = HK.HookRunner(state, "UTC", SW.Switches(sw_file), hooks)
    assert "n" not in r2.run(co, t + timedelta(hours=2))
    del sys.modules["aw_fake_hooks"]


def test_maintenance_calls_the_awareness_hooks(tmp_path):
    (tmp_path / "empty.json").write_text("{}")  # an empty switch file = every hook on
    SW.set_path(tmp_path / "empty.json")
    h = Harness(tmp_path)
    h.service.maintenance()
    st = HK.read_state(HK.state_path(h.cfg.home))
    assert {"memory_prune", "attention_tick", "summaries", "calendar_watch", "reminders_watch"} <= set(st)
    assert all(v["ok"] for v in st.values())


# ---- 9. preview --------------------------------------------------------------------------------------


@pytest.fixture
def fake_kind():
    mod = types.ModuleType("aw_fake_preview")
    mod.PREVIEW_KINDS = frozenset({"p1test"})

    def preview_run(cfg, eng, tick):
        return {
            "text": f"hello {eng['person']} {eng['args']} {eng['model']}",
            "model_run": True,
            "model": eng["model"],
            "cost_usd": 0.05,
        }

    mod.preview_run = preview_run
    sys.modules["aw_fake_preview"] = mod
    PV.register("p1test", "aw_fake_preview", role="morning_brief", usage_kind="brief", positional=("id",))
    yield mod
    PV._REGISTRY.pop("p1test", None)
    del sys.modules["aw_fake_preview"]


def test_preview_unregistered_or_unfilled_is_not_available(tmp_path, monkeypatch, capsys):
    from agent_harbor import cli

    h = Harness(tmp_path)
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    for kind in ("nope",):  # brief: A2 (0079), data_map: A2b (0082), today/week: A7 (0083)
        assert cli.main(["awareness", "preview", kind]) == 2
        assert "not available yet" in capsys.readouterr().out
    assert h.db.one("SELECT COUNT(*) FROM task")[0] == 0
    assert set(PV.names()) >= {
        "today",
        "week",
        "data_map",
        "calendar_scan",
        "reminders_scan",
        "memory_backfill",
        "brief",
        "tracker_refresh",
        "learn",
    }
    assert PV.parse_args(PV.get("brief"), ["--task-kind", "act"]) == {"task_kind": "act"}
    with pytest.raises(ValueError):
        PV.parse_args(PV.get("brief"), ["--task-kind", "sql"])


def test_preview_enqueues_runs_on_the_worker_and_writes_a_file_never_telegram(
    tmp_path, monkeypatch, capsys, fake_kind
):
    from agent_harbor import cli
    from agent_harbor.worker import engine_email as W

    h = Harness(tmp_path)
    with h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES ('p1', ?)", (h.db.now(),))
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    out0 = h.db.one("SELECT COUNT(*) FROM outbound_message")[0]
    assert cli.main(["awareness", "preview", "--scope", "personal:p1", "p1test", "42"]) == 0
    assert "queued preview p1test" in capsys.readouterr().out
    t = h.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    spec = json.loads(t["prompt"])
    assert (
        spec
        == {
            "awareness_preview": "p1test",
            "args": {"id": "42"},
            "deliver": "preview",
            "person": "p1",
            "scope": "personal:p1",
            "caller": spec["caller"],
        }
        and spec["caller"]
    )
    assert t["capability_class"] == PV.PREVIEW_CLASS and t["required_capability"] == W.ENGINE_CAPABILITY
    # the mini worker leases it as an engine step (never a chat session)
    c = h.client(MINI_TOKEN)
    assert (
        c.post(
            "/v1/register",
            json={
                "protocol_version": 1,
                "hostname": "h",
                "claude_version": "2.1.311",
                "capabilities": {W.ENGINE_CAPABILITY: True},
            },
        ).status_code
        == 200
    )
    lease = c.post("/v1/lease/next").json()["task"]
    eng = lease["engine"]
    assert eng["mode"] == "preview" and eng["deliver"] == "preview" and eng["kind"] == "p1test"
    assert eng["model"] == "sonnet" and eng["person"] == "p1" and eng["budget"]["model_ok"] is True
    assert "ticket" not in eng
    # worker side
    res = W.run_engine_task(None, lease, "mini")
    assert res.ok
    rep = json.loads(res.result)["engine"]
    assert rep["text"] == "hello p1 {'id': '42'} sonnet" and rep["model_run"] is True
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": res.result, "cost_usd": 0.05},
    )
    assert r.status_code == 200, r.text
    files = list((h.cfg.logs_dir / "preview").glob("p1test-*.txt"))
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert "hello p1" in files[0].read_text()
    assert h.db.one("SELECT COUNT(*) FROM outbound_message")[0] == out0  # nothing for Telegram
    u = h.db.one("SELECT kind, model, cost_usd, owner FROM engine_usage WHERE task_id=?", (t["task_id"],))
    assert u[:] == ("brief", "sonnet", 0.05, "p1")


def test_preview_runner_unfilled_kind_and_haiku_lease(fake_kind):
    # 0091 I2: every registered kind is filled in round 1 (A9 filled tracker_refresh, the last
    # one), so only an unregistered kind is left to answer "not available yet"
    assert PR.run_preview(None, {"kind": "zzz"})["text"].endswith("not available yet")
    rep = PR.run_preview(None, {"kind": "p1test", "person": "p1", "args": {}, "model": "haiku"})
    assert rep["model"] == "sonnet" and "sonnet" in rep["text"]


def test_preview_task_with_a_bad_spec_is_cancelled_not_run_as_chat(tmp_path):
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI
    from agent_harbor.worker import engine_email as W

    h = Harness(tmp_path)
    conv = int(
        h.db.conversation_for(int(h.cfg.authorized_user_id), None, None, "General", MINI)["conversation_id"]
    )
    tid = h.db.create_task(conv, "please run a chat", MINI, kind="chat", capability_class=PV.PREVIEW_CLASS)
    with h.db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    c = h.client(MINI_TOKEN)
    c.post(
        "/v1/register",
        json={
            "protocol_version": 1,
            "hostname": "h",
            "claude_version": "2.1.311",
            "capabilities": {W.ENGINE_CAPABILITY: True},
        },
    )
    assert c.post("/v1/lease/next").json().get("task") is None
    assert h.db.task(tid)["status"] == "cancelled"


def test_status_lines(tmp_path):
    db = _db(tmp_path)
    B.record(
        db,
        caller="s",
        scope="personal:p1",
        owner="p1",
        kind="brief",
        job_id=None,
        run_id=None,
        task_id=None,
        cost=0.25,
        model="opus",
    )
    from agent_harbor.awareness.status import status_lines

    lines = "\n".join(status_lines(db, tmp_path, SW.Switches(tmp_path / "none.json")))
    assert f"schema {len(migration_files())}" in lines
    assert "memory_item" in lines and "calendar_period" in lines
    assert "brief" in lines and "opus" in lines and "$0.25" in lines
    assert "summaries=on" in lines and "outbound queued in the last hour: 0" in lines


def test_engine_usage_owner_for_preview_scopes():
    assert B.owner_of("personal:p1") == "p1"


def test_storage_new_tables_stay_on_the_internal_db(tmp_path):
    # nothing on HomeData: the preview and hooks files live under the app home
    from agent_harbor.config import CoordinatorConfig

    cfg = CoordinatorConfig(home=tmp_path / "app")
    assert str(PV.preview_dir(cfg)).startswith(str(tmp_path / "app"))
    assert str(HK.state_path(cfg.home)).startswith(str(tmp_path / "app"))
    assert "HomeData" not in Path(MEM.__file__).read_text()
