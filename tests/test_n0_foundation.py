"""Task 0099 (N0 foundation of the 2026-10-29 night): migrations 0036-0048, contracts, kill switches,
settings keys, model roles, budget kinds, dispatch stubs, catalog entries, hook points and preview
kind stubs (handoff 2026-10-29 sections 7, 10, 11 and 18 "0099 N0")."""

from __future__ import annotations

import importlib
import json
import logging
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness

from agent_harbor import failures as F
from agent_harbor.awareness import _contract as C
from agent_harbor.awareness import attention as AT
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import models as M
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.awareness import summaries as SUM
from agent_harbor.awareness import switches as SW
from agent_harbor.db import repository as R
from agent_harbor.db.repository import Database
from agent_harbor.engine import budget as B
from agent_harbor.engine import executor as X
from agent_harbor.engine import ops as O
from agent_harbor.engine.store import EngineStore

ROOT = Path(__file__).resolve().parents[1]
NEW_TABLES = (
    "run_failure",
    "job_repair",
    "mail_action",
    "sender_block",
    "unsubscribe_attempt",
    "text_chat",
    "text_handle",
    "browser_grant",
    "browser_session",
    "child_profile",
    "child_enrollment",
    "school_source",
    "school_issue",
    "school_brief",
    "trip",
    "trip_segment",
    "reservation",
    "fare_watch",
    "fare_price",
    "travel_cursor",
    "subscription_candidate",
    "subscription_evidence",
    "subscription_cursor",
    "action_item",
    "action_event",
    "weather_cache",
    "weather_call",
)
NEW_KINDS = (
    "replan",
    "job_repair",
    "mail_auth",
    "triage_text",
    "school",
    "travel",
    "subscriptions",
    "action_tracker",
)
NEW_ROLES = (
    "replan_diagnose",
    "job_repair",
    "triage_text",
    "school_extract",
    "school_brief",
    "travel_extract",
    "subscription_extract",
)
NEW_PREVIEWS = {
    "failure_classify": ["--task", "7"],
    "job_repair": ["--job", "2"],
    "mail_auth": ["--message-id", "abc@example.com"],
    "messages_schema": [],
    "messages_scan": [],
    "browser_probe": [],
    "school": ["--child", "maya"],
    "travel_scan": [],
    "subscriptions_scan": [],
    "actions": [],
    "weather": ["--place", "home"],
}
# Contracts their package has filled since N0 (they no longer answer "not available yet"; each
# package's own suite tests them). Integration 0117 unions every package's entries here.
FILLED_MODULES = frozenset(
    {
        "agent_harbor.action_tracker",  # S4 0115
        "agent_harbor.job_repair",  # F3 0102
        "agent_harbor.mail_actions",  # X1 0103
        "agent_harbor.school",  # S1 0112
        "agent_harbor.subscriptions",  # S3 0114
        "agent_harbor.travel",  # S2 0113
        "agent_harbor.messages",  # M2 0108
        "agent_harbor.messages_send",  # M4 0109
        "agent_harbor.weather",  # W1 0121
    }
)
FILLED_PREVIEWS = frozenset(
    {
        "actions",  # S4 0115
        "failure_classify",  # F1 0100 + F2 0101 (filled at integration 0117)
        "job_repair",  # F3 0102
        "mail_auth",  # X1 0103
        "messages_schema",  # M1 0106
        "messages_scan",  # M1 0106
        "school",  # S1 0112
        "subscriptions_scan",  # S3 0114
        "travel_scan",  # S2 0113
        "weather",  # W1 0121
    }
)
NIGHT_OPS_MODULES = (
    "agent_harbor.failures",
    "agent_harbor.job_repair",
    "agent_harbor.mail_actions",
    "agent_harbor.messages",
    "agent_harbor.messages_send",
    "agent_harbor.school",
    "agent_harbor.travel",
    "agent_harbor.subscriptions",
    "agent_harbor.action_tracker",
    "agent_harbor.weather",
)
# bd05be9's budget.record statement (no model) and 05ada84's (with model), verbatim
OLD_USAGE_INSERT = (
    "INSERT OR IGNORE INTO engine_usage (caller, scope, owner, day, kind, job_id, run_id, task_id,"
    " cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
)
R2_USAGE_INSERT = (
    "INSERT OR IGNORE INTO engine_usage (caller, scope, owner, day, kind, job_id, run_id, task_id,"
    " cost_usd, created_at, model) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
)
OLD_DATA_MAP_INSERT = (
    "INSERT INTO data_map (person, scope, source, external_id, name, account, category,"
    " purpose, keywords, shared, writable, item_count, last_scanned_at, updated_at)"
    " VALUES (?,?,?,?,?,?,?,?,?, 'unknown', 'no', ?,?,?)"
)


def _action_row(c, now: str, key: str) -> int:
    """One engine_action row (the approval rows reference it)."""
    cur = c.execute(
        "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
        " idempotency_key, created_at, updated_at) VALUES ('shelly', 'personal:owner', 'owner',"
        " 'triage', 'send_reply', '{}', 'ph', ?, ?, ?)",
        (key, now, now),
    )
    return int(cur.lastrowid)


# ops filled by their packages since N0 (each package adds its own here)
FILLED_OPS = frozenset({"failure_list", "failure_get"})  # F1 0100
# tables a shipped package writes (the "stay empty" checks cover the rest)
FILLED_TABLES = (
    "weather_cache",  # W1 0121
    "weather_call",  # W1 0121
    "subscription_candidate",  # S3 0114
    "subscription_evidence",  # S3 0114
    "subscription_cursor",  # S3 0114
)
STUB_TABLES = tuple(t for t in NEW_TABLES if t not in FILLED_TABLES)


def _night_ops() -> list[str]:
    return sorted(op for op, v in O.DELEGATED.items() if v[0] in NIGHT_OPS_MODULES)


def _stub_ops() -> list[str]:
    """Night ops still answering "not available yet": not filled one by one (FILLED_OPS) and not
    in a module whose package has shipped (FILLED_MODULES)."""
    return [op for op in _night_ops() if op not in FILLED_OPS and O.DELEGATED[op][0] not in FILLED_MODULES]


# ---- 1. migrations ---------------------------------------------------------------------------------


def _schema_35_live(tmp_path: Path, monkeypatch) -> tuple[Path, dict]:
    """A schema-35 database with rows in every table 0036-0041 rebuild, like the mini's."""
    every = R.migration_files()
    monkeypatch.setattr(R, "migration_files", lambda: every[:35])
    live = Database(tmp_path / "live.sqlite")
    live.migrate()
    assert live.schema_version() == 35
    now = live.now()
    live.register_agent("mini-worker", "mini-worker", "h", "darwin", 1, "x", {})
    cid = int(live.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
    tid = live.create_task(cid, "hi", "mini-worker")
    c = live.conn
    c.execute(
        OLD_USAGE_INSERT,
        ("shelly", "personal", "owner", "2026-10-29", "triage_mail", None, None, None, 0.1, now),
    )
    c.execute(
        R2_USAGE_INSERT,
        (
            "shelly",
            "personal:owner",
            "owner",
            "2026-10-29",
            "data_map",
            None,
            None,
            None,
            0.2,
            now,
            "opus",
        ),
    )
    c.execute(
        OLD_DATA_MAP_INSERT,
        (
            "owner",
            "personal:owner",
            "calendar",
            "CAL1",
            "Home",
            "iCloud",
            "family",
            "p",
            "[]",
            3,
            now,
            now,
        ),
    )
    c.execute(
        "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
        " payload_hash, status, created_at, expires_at, send_hash, send_action) VALUES"
        " (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            tid,
            cid,
            "mini-worker",
            "shelly",
            "personal",
            "approval",
            "Send?",
            "h",
            "pending",
            now,
            now,
            "sh1",
            "contacts.add",
        ),
    )
    ask_id = int(c.execute("SELECT MAX(ask_id) FROM ask_request").fetchone()[0])
    aid = _action_row(c, now, "k-old")
    c.execute(
        "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash, action_id,"
        " task_id, ask_id, expires_at, created_at) VALUES ('ab12','shelly','personal','owner','mail.send',"
        " 'mh', ?, ?, ?, 9999999999, ?)",
        (aid, tid, ask_id, now),
    )
    c.commit()
    live.close()
    copy = tmp_path / "copy.sqlite"
    src, dst = sqlite3.connect(tmp_path / "live.sqlite"), sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    dst.close()
    monkeypatch.setattr(R, "migration_files", lambda: every)
    return copy, {"task_id": tid, "conv": cid, "ask_id": ask_id, "action_id": aid}


def test_schema_48_from_a_schema_35_copy_gapless_rows_kept_and_old_inserts_work(tmp_path, monkeypatch):
    every = R.migration_files()
    assert [v for v, _, _ in every] == list(range(1, len(every) + 1))  # gapless
    names = [n for v, n, _ in every if 36 <= v <= 51]  # 0130: later night migrations follow
    assert names == [
        "0036_data_map_scope.sql",
        "0037_engine_usage_kinds.sql",
        "0038_run_failure.sql",
        "0039_job_repair.sql",
        "0040_mail_actions.sql",
        "0041_helper_actions.sql",
        "0042_messages.sql",
        "0043_browser.sql",
        "0044_school.sql",
        "0045_travel.sql",
        "0046_subscriptions.sql",
        "0047_action_tracker.sql",
        "0048_weather_cache.sql",
        "0049_school_calendar.sql",  # S1b 0120
        "0050_replan_fresh_look.sql",  # 0126
        "0051_login_outage.sql",  # 0127
    ]
    copy, ids = _schema_35_live(tmp_path, monkeypatch)
    db = Database(copy)
    assert db.migrate() == list(range(36, len(every) + 1))
    assert db.schema_version() == len(every) == len(R.migration_files()) >= 52
    assert db.query("PRAGMA foreign_key_check") == [] and db.one("PRAGMA integrity_check")[0] == "ok"
    # every old row kept, with its kind and model
    rows = db.query("SELECT kind, model, round(cost_usd, 2) AS c FROM engine_usage ORDER BY usage_id")
    assert [tuple(r) for r in rows] == [("triage_mail", None, 0.1), ("data_map", "opus", 0.2)]
    assert [tuple(r) for r in db.query("SELECT map_id, scope, external_id FROM data_map")] == [
        (1, "personal:owner", "CAL1")
    ]
    a = db.one("SELECT ask_id, kind, send_hash, send_action FROM ask_request")
    assert tuple(a) == (ids["ask_id"], "approval", "sh1", "contacts.add")
    v = db.query("SELECT approval_id, action FROM harbor_mac_approval ORDER BY approval_id")
    assert [tuple(r) for r in v] == [("ab12", "mail.send"), (f"ask-{ids['ask_id']}", "contacts.add")]
    now = db.now()
    c = db.conn
    # the old code's inserts still work on schema 48
    c.execute(
        OLD_USAGE_INSERT,
        ("shelly", "personal", "owner", "2026-10-30", "triage_web", None, None, None, 0.1, now),
    )
    c.execute(
        R2_USAGE_INSERT,
        ("shelly", "personal", "owner", "2026-10-30", "learn", None, None, None, 0.1, now, "opus"),
    )
    c.execute(
        OLD_DATA_MAP_INSERT,
        (
            "owner",
            "personal:owner",
            "reminders",
            "L1",
            "Super",
            "iCloud",
            "grocery",
            "p",
            "[]",
            1,
            now,
            now,
        ),
    )
    c.execute(
        "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
        " payload_hash, status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            ids["task_id"],
            ids["conv"],
            "mini-worker",
            "shelly",
            "personal",
            "question",
            "Q?",
            "h2",
            "cancelled",
            now,
            now,
        ),
    )
    # new values accepted
    for kind in NEW_KINDS:
        c.execute(
            R2_USAGE_INSERT,
            (
                "shelly",
                "personal:owner",
                "owner",
                "2026-10-30",
                kind,
                None,
                None,
                None,
                0.01,
                now,
                "sonnet",
            ),
        )
    with pytest.raises(sqlite3.IntegrityError):  # an unknown kind (plain INSERT: OR IGNORE skips it)
        c.execute(
            R2_USAGE_INSERT.replace("OR IGNORE ", ""),
            ("shelly", "p", "s", "2026-10-30", "weather", None, None, None, 0, now, None),
        )
    c.execute(
        OLD_DATA_MAP_INSERT,
        ("owner", "family:shared", "calendar", "CAL1", "Home", "iCloud", "family", "p", "[]", 3, now, now),
    )
    with pytest.raises(sqlite3.IntegrityError):  # same scope twice is still one row
        c.execute(
            OLD_DATA_MAP_INSERT,
            ("owner", "personal:owner", "calendar", "CAL1", "H", "i", "f", "p", "[]", 3, now, now),
        )
    # the widened CHECK (accepted values: test_engine_approval_accepts_the_helper_actions...)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash, action_id,"
            " task_id, expires_at, created_at) VALUES ('zz','s','p','o','contacts.delete','p',?,?,1,?)",
            (ids["action_id"] + 99, ids["task_id"], now),
        )
    c.execute(
        "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
        " payload_hash, status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            ids["task_id"],
            ids["conv"],
            "mini-worker",
            "shelly",
            "personal",
            "takeover",
            "Take over?",
            "h3",
            "cancelled",
            now,
            now,
        ),
    )
    # 0023's trigger still burns a chat approval when its task ends
    c.execute("UPDATE task SET status='cancelled' WHERE task_id=?", (ids["task_id"],))
    assert db.one("SELECT send_used_at FROM ask_request WHERE ask_id=?", (ids["ask_id"],))[0] is not None
    c.commit()
    assert db.query("PRAGMA foreign_key_check") == []


def test_engine_approval_accepts_the_helper_actions_and_the_view_shows_them(tmp_path):
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    c = db.conn
    now = db.now()
    db.register_agent("mini-worker", "mini-worker", "h", "darwin", 1, "x", {})
    cid = int(db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
    tid = db.create_task(cid, "hi", "mini-worker")
    for n, action in enumerate(("mail.send", "mail.delete", "messages.send")):
        aid = _action_row(c, now, f"k{n}")
        c.execute(
            "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash, action_id,"
            " task_id, expires_at, created_at) VALUES (?, 'shelly', 'personal:owner', 'owner', ?, 'p',"
            " ?, ?, 1, ?)",
            (f"ap{n}", action, aid, tid, now),
        )
    rows = db.query("SELECT approval_id, action, decision FROM harbor_mac_approval ORDER BY approval_id")
    assert [tuple(r) for r in rows] == [
        ("ap0", "mail.send", "pending"),
        ("ap1", "mail.delete", "pending"),
        ("ap2", "messages.send", "pending"),
    ]
    # 0041 header: chat approvals already carry any action through send_action
    sql = (ROOT / "src/agent_harbor/db/migrations/0041_helper_actions.sql").read_text()
    assert "COALESCE(a.send_action, 'mail.send')" in sql


def test_every_new_table_has_person_and_scope_and_starts_empty(tmp_path):
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    for t in NEW_TABLES:
        cols = {r[1] for r in db.query(f"PRAGMA table_info({t})")}
        assert {"person", "scope"} <= cols, t
        assert db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t
    for t in ("run_failure", "job_repair", "mail_action", "browser_grant", "trip", "action_item"):
        assert {"caller", "owner"} <= {r[1] for r in db.query(f"PRAGMA table_info({t})")}, t
    g = {r[1] for r in db.query("PRAGMA table_info(browser_grant)")}
    assert {"mode", "token_hash", "site", "expires_at", "outcome"} <= g
    f = {r[1] for r in db.query("PRAGMA table_info(run_failure)")}
    assert {
        "error_signature",
        "attempt",
        "parent_failure_id",
        "original_task_id",
        "tools_tried",
        "cause_class",
    } <= f


def test_new_tables_stay_empty_through_a_day_of_maintenance_and_no_writer_is_enabled(tmp_path):
    sw = tmp_path / "awareness.json"
    sw.write_text("{}")  # everything on
    sw.chmod(0o600)
    SW.set_path(sw)
    try:
        h = Harness(tmp_path)
        assert h.db.schema_version() == len(R.migration_files()) >= 52
        runner = HK.HookRunner(tmp_path / "hooks.json", "UTC")
        ran: set[str] = set()
        real = runner.run
        runner.run = lambda co, now=None: ran.update(real(co, now)) or []
        h.service._aw_hooks = runner
        start = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
        for k in range(2 * 24 * 4):  # two days, every 15 minutes (05:00, 15:30 included)
            h.clock.t = start + timedelta(minutes=15 * k)
            h.service.maintenance()
        assert {"attention_producers", "replan", "messages_probe", "school", "travel_scan"} <= ran
        for t in STUB_TABLES:
            assert h.db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t
        for op in _stub_ops():
            assert not O.available(op), op
    finally:
        SW.set_path(None)


# ---- 2. budget and model roles ---------------------------------------------------------------------


def test_budget_accepts_the_new_kinds_and_has_no_caps(tmp_path):
    assert not hasattr(B, "CAP_RUNS") and not hasattr(B, "CAP_USD")  # task 0143b
    assert set(NEW_KINDS) <= set(B.KINDS)
    sql = next(s for v, _, s in R.migration_files() if v == 37)
    assert all(f"'{k}'" in sql for k in B.KINDS)  # = the CHECK
    h = Harness(tmp_path)
    for kind in NEW_KINDS:
        tid = None
        assert B.record(
            h.db,
            caller="shelly",
            scope="personal:owner",
            owner="owner",
            kind=kind,
            job_id=None,
            run_id=None,
            task_id=tid,
            cost=0.01,
            model="haiku",
        )
    rows = h.db.query("SELECT kind, model FROM engine_usage ORDER BY usage_id")
    assert [r["kind"] for r in rows] == list(NEW_KINDS) and {r["model"] for r in rows} == {None}
    with pytest.raises(ValueError):
        B.record(
            h.db,
            caller="s",
            scope="p",
            owner="o",
            kind="weather",
            job_id=None,
            run_id=None,
            task_id=None,
            cost=0,
        )


@pytest.mark.parametrize("role", NEW_ROLES)
def test_new_roles_default_sonnet_allow_opus_refuse_haiku_and_local(role, caplog):
    assert M.ROLES[role].default == "sonnet"
    assert M.model_for(role, {}, {}) == "sonnet"
    assert M.model_for(role, {M.setting_key(role): "opus"}, {}) == "opus"
    assert M.model_for(role, {}, {"HARBOR_MODEL_" + role.upper(): "opus"}) == "opus"
    caplog.set_level(logging.WARNING, logger="agent_harbor.awareness.models")
    for bad in ("haiku", "claude-haiku-4", "local"):
        assert M.model_for(role, {M.setting_key(role): bad}, {}) == "sonnet"
        assert M.check_lease_model(bad, role) == "sonnet"
    assert M.REFUSED_MARK in caplog.text
    assert REG.lookup(M.setting_key(role)) is not None
    with pytest.raises(ValueError):
        REG.validate(M.setting_key(role), "haiku")


# ---- 3. kill switches ------------------------------------------------------------------------------


def test_new_switches_missing_is_on_false_is_off_within_a_tick(tmp_path, caplog):
    assert SW.NIGHT_0099 == (
        "replan",
        "job_repair",
        "mail_actions",
        "messages_watch",
        "messages_send",
        "browser",
        "school",
        "travel",
        "subscriptions",
        "action_tracker",
        "weather",
        "school_calendar",  # S1b 0120
    )
    # tasks 0130-0137 (WP1 added them at once) and 0140 (WP9): their own group, also missing = on
    assert SW.NIGHT_1115 == (
        "chat_lane",
        "chat_prompt_v2",
        "topic_timeline",
        "card_binding",
        "quiet_system",
        "stream_replies",
        "fast_path",
        "usage_page",
        "photo_chat",
        "whisper_active_hours",
        "voice_replies",
        "family_folder",
    )
    assert not set(SW.NIGHT_0099 + SW.NIGHT_1115) & set(SW.FAIL_CLOSED)
    p = tmp_path / "awareness.json"
    s = SW.Switches(p)
    assert all(s.enabled(k) for k in SW.NIGHT_0099 + SW.NIGHT_1115)  # missing file: still on
    p.write_text(json.dumps({"browser": False, "weather": "no"}))
    assert not s.enabled("browser") and s.enabled("weather") and s.enabled("school")
    p.write_text(json.dumps({"browser": True, "school": False, "replan": False}))
    os.utime(p, ns=(p.stat().st_mtime_ns + 10**9, p.stat().st_mtime_ns + 10**9))
    assert s.enabled("browser") and not s.enabled("school") and not s.enabled("replan")  # next read
    # unreadable or a symlink: ignored with a log line, the new keys stay on
    caplog.set_level(logging.WARNING, logger="agent_harbor.awareness.switches")
    p.write_text("{not json")
    os.utime(p, ns=(p.stat().st_mtime_ns + 2 * 10**9, p.stat().st_mtime_ns + 2 * 10**9))
    assert all(s.enabled(k) for k in SW.NIGHT_0099) and "unreadable" in caplog.text
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"browser": False}))
    p.unlink()
    p.symlink_to(real)
    assert s.enabled("browser") and "symlink" in caplog.text
    # the coordinator's new file does not list them (they ship on)
    fresh = tmp_path / "fresh.json"
    assert SW.ensure_file(fresh) and not set(json.loads(fresh.read_text())) & set(SW.NIGHT_0099)


def test_engine_connectors_hard_off(tmp_path):
    f = tmp_path / "engine-connectors.json"
    assert X.read_hard_off(f) == dict.fromkeys(X.HARD_OFF_KEYS, False)  # missing file: none off
    f.write_text(json.dumps({"calendar": True, "reminders": True}))
    assert not any(X.read_hard_off(f).values())  # today's mini file: all four on
    f.write_text(json.dumps({"calendar": True, "messages_send": False, "browser": "false"}))
    assert (
        X.hard_off(f, "messages_send") and not X.hard_off(f, "browser") and not X.hard_off(f, "mail_actions")
    )
    f.write_text("[1]")
    assert all(X.read_hard_off(f).values())  # present but not an object: fail closed
    f.write_text("{oops")
    assert all(X.read_hard_off(f).values())
    with pytest.raises(KeyError):
        X.hard_off(f, "calendar")
    # the calendar/reminders reader is unchanged
    assert X.read_connector_switch(f) == {"calendar": False, "reminders": False}


# ---- 4. settings -----------------------------------------------------------------------------------


def test_settings_defaults_of_sections_3_and_10():
    want = {
        "access.messages.read": "on",
        "access.messages.send": True,
        "access.messages.groups": True,
        "access.messages.sms": True,
        "messages.reply_nudge_h": 3,
        "messages.important": [],
        "messages.mute": [],
        "autonomy.mail_junk": "tell",
        "autonomy.mail_block": "tell",
        "autonomy.mail_delete": "ask",
        "autonomy.text_reply": "ask",
        "autonomy.mute_chat": "silent",
        "autonomy.mark_handled": "silent",
        "browser.watch_card": True,
        "browser.shots_keep_days": 7,
        "school.stale_days": 14,
        "travel.checkin_hours": 24,
        "subscriptions.renewal_days.monthly": 3,
        "subscriptions.renewal_days.annual": 14,
        "weather.home": None,
        "weather.contact_ua": None,
    }
    for k, v in want.items():
        assert REG.lookup(k) is not None and REG.default(k) == v, k
    gone = ("limits.max_turns.chat", "limits.max_turns.act", "limits.max_turns.run")
    gone += ("budget.runs", "budget.usd")
    for k in gone:
        assert REG.lookup(k) is None, k  # task 0143b: no turn limits, no daily engine budget
    assert REG.validate("autonomy.mail_junk", "silent") == "silent"
    assert REG.validate("autonomy.mail_block", "tell") == "tell"
    with pytest.raises(ValueError):
        REG.validate("autonomy.mail_block", "ask")
    assert REG.validate("weather.home", {"lat": 39.7, "lon": -104.9, "label": "home"})["lat"] == 39.7
    for bad in ({"lat": 91, "lon": 0}, {"lat": True, "lon": 0}, "39,-104", {"lat": 1, "lon": 2, "x": 3}):
        with pytest.raises(ValueError):
            REG.validate("weather.home", bad)
    assert REG.validate("messages.important", ["Andy"]) == ["Andy"]
    assert REG.validate("access.messages.read", "off") == "off"


@pytest.mark.parametrize("typ", ["mail_delete", "text_reply"])
@pytest.mark.parametrize("value", ["silent", "tell", "ask", "off"])
def test_text_reply_and_mail_delete_cannot_be_set_below_ask(typ, value):
    assert typ in REG.RISKY_TYPES
    with pytest.raises(ValueError, match="always asks"):
        REG.validate(f"autonomy.{typ}", value)


def test_settings_show_lists_the_new_keys(tmp_path):
    from agent_harbor.awareness import settings as S

    keys = S.keys_for_show()
    assert {"access.messages.send", "autonomy.text_reply", "weather.home"} <= set(keys)
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    assert S.effective(db, "owner", "personal:owner", "messages.reply_nudge_h") == 3
    lines = S.show_lines(db, "owner", "personal:owner", ["autonomy.mail_delete", "weather.home"])
    assert len(lines) == 2 and all("(default)" in ln for ln in lines)


# ---- 5. contracts and dispatch stubs ---------------------------------------------------------------


def test_every_contract_function_answers_not_available_yet():
    from agent_harbor import (
        mail_actions,
        messages_send,
        subscriptions,
        weather,
    )

    p, s = "owner", "personal:owner"
    calls = {
        # job_repair.diagnose / apply / undo: filled by F3 0102 (tests/test_job_repair_f3.py)
        # mail_actions.*: filled by X1 0103 (tests/test_mail_actions_x1.py)
        # messages_store.schema_check / scan / replied_since: filled by M1 0106 (tests/test_messages_m1.py)
        # messages_send.*: filled by M4 0109 (tests/test_messages_send_m4.py)
        # browser.*: filled by B1 (0107, tests/test_browser_b1.py) and B2 (0110 takeover,
        # tests/test_browser_b2.py)
        # school.check / status: filled by S1 0112 (tests/test_school_s1.py)
        # travel.scan: filled by S2 0113 (tests/test_travel_s2.py)
        # subscriptions.scan: filled by S3 0114 (tests/test_subscriptions_s3.py)
        # action_tracker.create / update / set_status: filled by S4 0115 (tests/test_action_tracker.py)
    }
    for what, call in calls.items():
        r = call()
        assert isinstance(r, C.Result) and not r.ok and not r.available, what
        assert r.text == f"{what} is not available yet", what
    assert F.classify({"error_subtype": "error_max_turns"}) is F.CauseClass.TURN_LIMIT  # F1 filled it
    assert weather.get(None, p, s, latlon=(1, 2), kind="now", days=99).available  # W1 shipped
    assert subscriptions.scan(None, p, s).available  # S3 shipped (switched off in tests)
    assert messages_send.payload(p, s, to="+15125550100", body="hi")["action"] == "messages.send"  # M4
    assert mail_actions.AVAILABLE_OPS  # X1 0103 filled it (tests/test_mail_actions_x1.py)
    assert list(F.CauseClass) and F.CauseClass("turn_limit") is F.CauseClass.TURN_LIMIT
    sql = next(s for v, _, s in R.migration_files() if v == 51)  # 0127 widened 0038's CHECK
    assert all(f"'{c.value}'" in sql for c in F.CauseClass)


def test_error_signature_strips_ids_numbers_and_times():
    a = F.error_signature(
        "turn_limit", "error_max_turns after 9 turns at 2026-10-29T21:03:11Z task 411", "harbor-mail"
    )
    b = F.error_signature(
        F.CauseClass.TURN_LIMIT, "error_max_turns after 8 turns at 2026-10-30T01:00:00Z task 5", "harbor-mail"
    )
    assert a == b and len(a) == 64
    assert a != F.error_signature("turn_limit", "error_max_turns after 9 turns", "harbor-drive")
    assert a != F.error_signature("transient", "error_max_turns after 9 turns", "harbor-mail")


def test_every_stub_op_answers_not_available_yet_and_is_not_listed(tmp_path):
    from agent_harbor.engine.act import CallContext

    assert len(_night_ops()) == 34
    ops = _stub_ops()
    h = Harness(tmp_path)
    desk = h.service.engine_desk
    ctx = CallContext("shelly", "personal:owner", "owner", "shelly", "chat", None, None)
    for op in ops:
        mod = O.owner_module(op)
        assert mod is not None and mod.__name__ == O.DELEGATED[op][0], op
        if mod.__name__ in FILLED_MODULES:
            continue
        assert op not in getattr(mod, "AVAILABLE_OPS", ()), op
        assert not O.available(op), op
        res = desk.call(ctx, op, {"id": 1})
        assert res.status == "refused" and "not available yet" in res.text, (op, res.text)
    for t in NEW_TABLES:
        assert h.db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t


def test_catalog_enables_shelly_for_everything_inky_only_failures_and_weather():
    mf = json.loads((ROOT / "tools/engine/manifest.json").read_text())
    assert mf["version"] == "1.1.0"
    for op in _night_ops():
        assert O.op_enabled(op, ["shelly"], "personal:owner"), op
        assert not O.op_enabled(op, ["shelly"], "work"), op
        assert not O.op_enabled(op, ["stranger"], "personal:owner"), op
        inky = O.op_enabled(op, ["inky"], "personal:owner")
        assert inky == (op.startswith("failure_") or op.startswith("weather_")), op
    # 0117 (fix j): those Inky op entries are inert: the engine tool itself is not Inky's, so Inky
    # has no failure_* / weather_* engine ops tonight (weather reaches Inky only through its own
    # harbor-weather CLI entry, tools/weather)
    assert "inky" not in mf["agents"] and mf["agents"] == ["shelly", "family:*"]
    wx = json.loads((ROOT / "tools/weather/manifest.json").read_text())
    assert wx["type"] == "cli" and "inky" in wx["agents"]
    # no agent-name branch in the new modules: names come from agents.display / the catalog
    for mod in (
        *NIGHT_OPS_MODULES,
        "agent_harbor.replan",
        "agent_harbor.messages_watch",
        "agent_harbor.browser.api",
    ):
        src = Path(importlib.import_module(mod).__file__).read_text()
        assert '== "shelly"' not in src and "== 'shelly'" not in src and '== "inky"' not in src, mod


# ---- 6. hook points --------------------------------------------------------------------------------


def test_coordinator_failure_hook_fires_once_and_the_reply_is_unchanged(tmp_path):
    seen: list = []
    F.on_failure(lambda ctx, ev: seen.append(ev))
    try:
        h = Harness(tmp_path)
        with h.db.tx() as c:
            c.execute("INSERT INTO profile_person (person, created_at) VALUES ('owner', ?)", (h.db.now(),))
        mini = h.register(MINI_TOKEN)
        cid = int(h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
        tid = h.db.create_task(cid, "mark the email as spam", "mini-worker")
        lease = mini.post("/v1/lease/next").json()["task"]
        r = mini.post(
            f"/v1/executions/{lease['execution_id']}/complete",
            json={"fencing_token": lease["fencing_token"], "status": "failed", "error": "error_max_turns"},
        )
        assert r.status_code == 200, r.text
        assert len(seen) == 1
        ev = seen[0]
        assert (ev.origin, ev.task_id, ev.scope, ev.person, ev.caller) == (
            "chat",
            tid,
            "personal:owner",
            "owner",
            "shelly",
        )
        assert ev.error == "error_max_turns"
        texts = [r["text"] for r in h.db.query("SELECT text FROM outbound_message")]
        # F1 0100: the new line (conftest has `replan` off since 0117, so it is the final line)
        assert any("ran out of steps" in t for t in texts)
        assert not any("failed: error_max" in t for t in texts)
        assert h.db.one("SELECT COUNT(*) FROM run_failure")[0] == 1  # F1 writes exactly one
        assert ev.failure_id == h.db.one("SELECT failure_id FROM run_failure")[0]
    finally:
        F.clear_runtime_handlers()


def test_a_broken_failure_handler_never_breaks_the_failure_path(tmp_path, caplog):
    F.on_failure(lambda ctx, ev: 1 / 0)
    try:
        ev = F.FailureEvent("chat", "owner", "personal:owner", "shelly", "owner")
        caplog.set_level(logging.ERROR, logger="agent_harbor.failures")
        assert F.fire(None, ev) == len(F.HANDLERS)  # the built-in stubs ran, the bad one was logged
        assert "failure handler" in caplog.text
    finally:
        F.clear_runtime_handlers()


def _job(db, kind="watch") -> tuple[int, int]:
    now = db.now()
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO job (caller, scope, owner, creator, kind, title, schedule, tz, anchor_at,"
            " created_at, updated_at) VALUES ('shelly', 'personal:owner', 'owner', 'shelly', ?, 't',"
            " 'every 1d', 'UTC', ?, ?, ?)",
            (kind, now, now, now),
        )
        jid = int(cur.lastrowid)
        cur = c.execute(
            "INSERT INTO job_run (job_id, caller, scope, owner, slot, state, fired_at) VALUES"
            " (?, 'shelly', 'personal:owner', 'owner', ?, 'dispatched', ?)",
            (jid, now, now),
        )
    return jid, int(cur.lastrowid)


def test_job_failure_hook_fires_for_failed_runs_only(tmp_path):
    seen: list = []
    F.on_failure(lambda ctx, ev: seen.append(ev))
    try:
        db = Database(tmp_path / "a.sqlite")
        db.migrate()
        store = EngineStore(db)
        jid, rid = _job(db)
        store.finish_run(rid, False, "probe failed: timeout")
        assert len(seen) == 1 and (seen[0].origin, seen[0].job_id, seen[0].run_id) == ("job", jid, rid)
        assert seen[0].scope == "personal:owner" and seen[0].error == "probe failed: timeout"
        store.finish_run(rid, False, "again")  # already final: nothing
        _, rid2 = _job(db)
        store.finish_run(rid2, True)
        assert len(seen) == 1
    finally:
        F.clear_runtime_handlers()


def test_new_hook_slots_and_switch_gating(tmp_path):
    want = {
        "attention_producers": ("agent_harbor.awareness.attention", "run_producers", None, 60, None),
        "replan": ("agent_harbor.replan", "tick", "replan", 60, None),
        "job_repair_sweep": ("agent_harbor.job_repair", "sweep", "job_repair", 300, None),
        "messages_probe": ("agent_harbor.messages_watch", "probe_tick", "messages_watch", 180, None),
        "messages": ("agent_harbor.messages", "tick", "messages_watch", 60, None),
        "school": ("agent_harbor.school", "daily_tick", "school", None, "15:30"),
        "travel_scan": ("agent_harbor.travel", "scan_tick", "travel", None, "05:00"),
        "travel": ("agent_harbor.travel", "tick", "travel", 900, None),
        "subscriptions_scan": ("agent_harbor.subscriptions", "scan_tick", "subscriptions", None, "05:00"),
    }
    by = {x.name: x for x in HK.HOOKS}
    for name, (mod, func, switch, every, daily) in want.items():
        x = by[name]
        assert (x.module, x.func, x.switch, x.every_s, x.daily_at) == (mod, func, switch, every, daily), name
        assert callable(getattr(importlib.import_module(mod), func))
    p = tmp_path / "awareness.json"
    p.write_text(json.dumps({k: False for k in SW.NIGHT_0099}))
    runner = HK.HookRunner(tmp_path / "hooks.json", "UTC", SW.Switches(p), hooks=tuple(by[n] for n in want))

    class Co:
        db = None

    ran = runner.run(Co(), datetime(2026, 11, 2, 16, 0, tzinfo=UTC))
    assert ran == ["attention_producers"]  # every other slot is off with its switch


def test_attention_producers_registry_and_runner(tmp_path):
    assert {p.name: (p.switch, p.source) for p in AT.PRODUCERS} == {
        "texts": ("messages_watch", "texts"),
        "travel": ("travel", "travel"),
        "subscriptions": ("subscriptions", "subscriptions"),
        "school": ("school", "school"),
        "weather": ("weather", "weather"),
        "family": ("family_folder", "family"),  # WP9 0140
    }
    assert all(p.source in AT.SOURCES for p in AT.PRODUCERS)
    db = Database(tmp_path / "a.sqlite")
    db.migrate()

    class Co:
        pass

    co = Co()
    co.db = db
    on = SW.Switches(tmp_path / "missing.json")
    assert AT.run_producers(co, datetime.now(UTC), switches=on) == {k.name: 0 for k in AT.PRODUCERS}
    import sys
    import types

    mod = types.ModuleType("n0_fake_producer")

    def sigs(co, now):
        base = dict(
            caller="shelly",
            scope="personal:owner",
            owner="owner",
            person="owner",
            category="weather:warning",
            title="Winter Storm Warning",
            urgency="today",
        )
        return [AT.Signal(source="weather", ref="w1", **base), AT.Signal(source="mail", ref="w2", **base)]

    mod.sigs = sigs
    sys.modules["n0_fake_producer"] = mod
    try:
        fake = (AT.Producer("fake", "n0_fake_producer", "sigs", "weather", "weather"),)
        assert AT.run_producers(co, datetime.now(UTC), fake, on) == {"fake": 1}  # wrong source dropped
        assert db.one("SELECT COUNT(*) FROM signal")[0] == 1
        off = tmp_path / "off.json"
        off.write_text(json.dumps({"weather": False}))
        assert AT.run_producers(co, datetime.now(UTC), fake, SW.Switches(off)) == {}
    finally:
        del sys.modules["n0_fake_producer"]


def test_summary_section_providers(tmp_path):
    assert set(SUM.SECTION_PROVIDERS) == {"travel", "subscriptions", "actions", "weather", "school", "family"}
    for name, (mod, func, switch) in SUM.SECTION_PROVIDERS.items():
        assert callable(getattr(importlib.import_module(mod), func)) and switch in SW.KEYS, name
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    now = datetime(2026, 11, 2, 14, 30, tzinfo=UTC)
    base = SUM.gather(db, "owner", "personal:owner", "today", now, "UTC")
    assert base["items"] == []  # the stubs add nothing

    def prov(c, person, scope, kind, now, tz):
        return [
            {"ref": "n0test:1", "section": "travel", "text": "DEN to MEX tomorrow 07:10"},
            {"ref": "n0test:2", "section": "nope", "text": "Sunny, 18 C"},
            {"ref": "other:3", "section": "know", "text": "dropped: wrong prefix"},
            {"ref": "n0test:4", "section": "know", "text": "two\nlines"},
        ]

    SUM.register_section_provider("n0test", prov)
    try:
        got = SUM.gather(db, "owner", "personal:owner", "today", now, "UTC")["items"]
        assert [(i["ref"], i["section"]) for i in got] == [("n0test:1", "travel"), ("n0test:2", "know")]
        week = SUM.gather(db, "owner", "personal:owner", "week", now, "UTC")["items"]
        assert ("n0test:2", "coming") in [(i["ref"], i["section"]) for i in week]  # week has no "know"
        with sqlite3.connect(tmp_path / "a.sqlite") as conn:  # lease time: a plain connection
            conn.row_factory = sqlite3.Row
            assert len(SUM.gather(conn, "owner", "personal:owner", "today", now, "UTC")["items"]) == 2
    finally:
        SUM._RUNTIME_PROVIDERS.pop("n0test", None)


# ---- 7. preview kinds ------------------------------------------------------------------------------


def test_preview_kinds_are_registered_as_stubs():
    for name in NEW_PREVIEWS:
        k = PV.get(name)
        assert k is not None and PV.filled(name), name
        if k.role is not None:
            assert k.role in M.ROLES and k.usage_kind in B.KINDS, name
        assert PV.parse_args(k, NEW_PREVIEWS[name]) is not None


@pytest.mark.parametrize("kind", sorted(set(NEW_PREVIEWS) - FILLED_PREVIEWS))
def test_preview_kind_enqueues_deliver_preview_and_never_sends_telegram(kind, tmp_path, monkeypatch, capsys):
    from agent_harbor import cli
    from agent_harbor.worker import engine_email as W

    h = Harness(tmp_path)
    with h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES ('p1', ?)", (h.db.now(),))
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    out0 = h.db.one("SELECT COUNT(*) FROM outbound_message")[0]
    assert cli.main(["awareness", "preview", "--scope", "personal:p1", kind, *NEW_PREVIEWS[kind]]) == 0
    assert f"queued preview {kind}" in capsys.readouterr().out
    t = h.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    spec = json.loads(t["prompt"])
    assert spec["awareness_preview"] == kind and spec["deliver"] == "preview" and spec["person"] == "p1"
    c = h.client(MINI_TOKEN)
    reg = {
        "protocol_version": 1,
        "hostname": "h",
        "claude_version": "2.1.311",
        "capabilities": {W.ENGINE_CAPABILITY: True},
    }
    assert c.post("/v1/register", json=reg).status_code == 200
    lease = c.post("/v1/lease/next").json()["task"]
    eng = lease["engine"]
    assert eng["mode"] == "preview" and eng["deliver"] == "preview" and eng["kind"] == kind
    if PV.get(kind).role:
        assert eng["model"] == "sonnet"
    res = W.run_engine_task(None, lease, "mini")
    assert res.ok
    rep = json.loads(res.result)["engine"]
    # browser_probe is filled by B1 (0107): no Playwright/Chromium in the test home -> a FAIL report;
    # every other kind here is still a stub (filled kinds are in FILLED_PREVIEWS, tested by their package)
    expect = "browser_probe: FAIL" if kind == "browser_probe" else "not available yet"
    assert expect in rep["text"] and rep["model_run"] is False
    eid, fence = lease["execution_id"], lease["fencing_token"]
    r = c.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": res.result},
    )
    assert r.status_code == 200, r.text
    files = list((h.cfg.logs_dir / "preview").glob(f"{kind}-*.txt"))
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert expect in files[0].read_text()
    assert h.db.one("SELECT COUNT(*) FROM outbound_message")[0] == out0  # nothing for Telegram
    assert h.db.one("SELECT COUNT(*) FROM engine_usage")[0] == 0  # no model ran
    for tname in NEW_TABLES:
        assert h.db.one(f"SELECT COUNT(*) FROM {tname}")[0] == 0, tname


def test_status_lists_the_new_tables_and_switches(tmp_path):
    from agent_harbor.awareness import status as ST

    h = Harness(tmp_path)
    lines = "\n".join(ST.status_lines(h.db, h.cfg.home, SW.Switches(tmp_path / "x.json")))
    assert f"schema {len(R.migration_files())}" in lines
    for t in NEW_TABLES:
        assert t in lines, t
    for k in SW.NIGHT_0099:
        assert f"{k}=on" in lines, k
