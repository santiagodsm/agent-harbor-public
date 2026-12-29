"""Task 0091 (I1): the cross-package points wave 1 left open, one focused test each.

- A7 reads its schedule and quiet hours through A4a's readers (settings.morning_brief,
  week_brief_time, in_quiet_hours); the old matters digest time follows morning_brief.time.
- A1 forget also blanks the "Remembered: ..." line in outbound_message and edits the sent
  Telegram message to "(forgotten)".
- Migrations 0027-0035 on a schema-26 copy: gapless, and the old code's inserts still work.
(A7 -> A3 instruction card: tests/test_attention.py; A2b/A8 -> A1 add_fact: the data map and
calendar tests; /instructions menu entry: tests/test_bot_commands.py.)
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, time

from phase1_helpers import AUTH, Harness
from test_ask_tool import btn, callback

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import attention as A
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import summaries as SUM
from agent_harbor.db import repository as R
from agent_harbor.engine import act

P, SC = "owner", "personal:owner"
TZ = "America/Denver"


def _set(h, key: str, value) -> None:
    h.db.conn.execute(
        "INSERT OR REPLACE INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES (?, ?, ?, ?, 1, 1, 'x')",
        (P, SC, key, json.dumps(value)),
    )


# ---- A7 reads A4a's settings ------------------------------------------------------------------------


def test_a7_schedule_and_quiet_hours_come_from_a4a_settings(tmp_path):
    h = Harness(tmp_path)
    db = h.db
    sat, mon = date(2026, 10, 31), date(2026, 11, 2)
    # nothing set: decision 4 defaults (07:30 weekdays, 08:30 weekends), Sun 17:00, mode model
    assert SUM.today_at(db, P, SC, mon) == time(7, 30) and SUM.today_at(db, P, SC, sat) == time(8, 30)
    assert SUM.week_at(db, P, SC) == (6, time(17, 0)) and SUM.today_mode(db, P, SC) == "model"
    _set(h, "morning_brief.time", "09:15")
    _set(h, "morning_brief.mode", "off")
    _set(h, "week_brief.time", "Wed 18:00")
    _set(h, "quiet_hours", "11:00-13:00")
    assert SUM.today_at(db, P, SC, sat) == time(9, 15) and SUM.today_mode(db, P, SC) == "off"
    assert SUM.week_at(db, P, SC) == (2, time(18, 0))
    noon = datetime(2026, 11, 2, 19, 0, tzinfo=UTC)  # 12:00 in Denver
    assert A.quiet_now(db, P, SC, noon, TZ) is True
    assert A.quiet_now(db, P, SC, datetime(2026, 11, 2, 22, 0, tzinfo=UTC), TZ) is False
    assert SUM.due(db, P, SC, "today", noon, TZ) is None  # mode off
    # a bad stored value: A4a's validated default, never a crash
    _set(h, "week_brief.time", "Someday")
    assert SUM.week_at(db, P, SC) == (6, time(17, 0))
    # the old digest (summaries switch off) follows his morning_brief.time too
    assert h.gw.matters._digest_at() == time(9, 15)
    h.db.conn.execute("DELETE FROM setting WHERE key='morning_brief.time'")
    assert h.gw.matters._digest_at() == time(7, 30)  # back to the config value


# ---- A1 forget leaves no words in the outbox ---------------------------------------------------------


def test_forget_blanks_the_remembered_line_in_the_outbox_and_edits_telegram(tmp_path):
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(
        conv["conversation_id"], "remember", "mini-worker", kind="chat", capability_class=act.ACT_CLASS
    )
    desk = h.service.engine_desk
    c = desk.context_for_task("mini-worker", h.db.task(tid))
    r = desk.call(c, "memory_add", {"kind": "person", "subject": "Andy", "text": "Andy likes orchids"})
    assert r.status == "ok"
    line = h.db.one("SELECT * FROM outbound_message WHERE text LIKE '%Remembered: Andy likes orchids%'")
    assert line is not None and "eng:u:" in line["reply_markup"]
    asyncio.run(h.gw.flush_outbox())
    sent = h.db.one("SELECT telegram_message_id FROM outbound_message WHERE id=?", (line["id"],))[0]
    assert sent is not None
    mid = r.data["memory_id"]
    # /memory andy -> [Forget <n>]
    asyncio.run(h.send("/memory andy"))
    listing = h.db.one("SELECT reply_markup FROM outbound_message ORDER BY id DESC LIMIT 1")[0]
    asyncio.run(h.gw.handle_update(callback(h, btn(listing, f"Forget {mid}"))))
    assert h.db.one("SELECT status FROM memory_item WHERE memory_id=?", (mid,))[0] == "forgotten"
    row = h.db.one("SELECT text FROM outbound_message WHERE id=?", (line["id"],))
    assert "orchids" not in row["text"] and MEM.FORGOTTEN_LINE in row["text"]
    edits = [d for e, d in h.bot.calls if e == "editMessageText" and d["message_id"] == sent]
    assert edits and "orchids" not in edits[-1]["text"] and MEM.FORGOTTEN_LINE in edits[-1]["text"]
    add_row = h.db.one("SELECT result FROM engine_action WHERE action_id=?", (r.action_id,))
    assert "orchids" not in add_row["result"]  # A1: the engine log copy of the line is blanked
    # nothing kept in the outbox or the memory tables (the forget's [Undo] payload keeps the words
    # for 7 days by design, then the hourly prune blanks it: tests/test_awareness_a1_memory.py)
    for t in ("outbound_message", "memory_item", "memory_event"):
        for r_ in h.db.query(f"SELECT * FROM {t}"):
            assert "orchids" not in json.dumps([r_[k] for k in r_.keys()], default=str), t


def test_forget_from_a_chat_session_blanks_the_outbox_too(tmp_path):
    """A forget that does not come through /memory (a chat session's engine call): the DB copy is
    blanked; the Telegram message stays as sent (no gateway edit from the coordinator path)."""
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(
        conv["conversation_id"], "remember", "mini-worker", kind="chat", capability_class=act.ACT_CLASS
    )
    desk = h.service.engine_desk
    c = desk.context_for_task("mini-worker", h.db.task(tid))
    r = desk.call(
        c, "memory_add", {"kind": "person", "subject": "Leo", "text": "Leo plays futbol on Thursdays"}
    )
    f = desk.call(c, "memory_forget", {"id": r.data["memory_id"]})
    assert f.status == "ok"
    assert not h.db.query("SELECT 1 FROM outbound_message WHERE text LIKE '%futbol%'")


# ---- migrations ---------------------------------------------------------------------------------------

# bd05be9's statements, verbatim (the code on the mini before this night)
OLD_USAGE_INSERT = (
    "INSERT OR IGNORE INTO engine_usage (caller, scope, owner, day, kind, job_id, run_id, task_id,"
    " cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
)
OLD_PROVENANCE_INSERT = (
    "INSERT INTO context_provenance (execution_id, task_id, conversation_id, agent_id, project,"
    " source_kind, source_ref, revision, content_sha256, bytes_used, truncated, created_at)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)


def test_migrations_27_to_35_gapless_on_a_schema_26_copy_and_old_inserts_still_work(tmp_path, monkeypatch):
    every = R.migration_files()
    assert [v for v, _, _ in every] == list(range(1, len(every) + 1))  # gapless
    every = every[:35]  # that night's files (0099's 36-48: test_n0_foundation)
    monkeypatch.setattr(R, "migration_files", lambda: every[:26])
    live = R.Database(tmp_path / "live.sqlite")
    live.migrate()
    assert live.schema_version() == 26
    live.register_agent("mini-worker", "mini-worker", "h", "darwin", 1, "x", {})
    cid = int(live.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
    live.create_task(cid, "hi", "mini-worker")
    eid = live.lease_next("mini-worker", 600)["execution_id"]
    live.close()
    copy = tmp_path / "copy.sqlite"
    src, dst = sqlite3.connect(tmp_path / "live.sqlite"), sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    dst.close()
    monkeypatch.setattr(R, "migration_files", lambda: every)
    db = R.Database(copy)
    assert db.migrate() == list(range(27, 36))
    assert db.schema_version() == 35 == len(every)
    now = db.now()
    db.conn.execute(
        OLD_USAGE_INSERT,
        ("shelly", "personal", "owner", "2026-10-29", "triage_mail", None, None, None, 0.1, now),
    )
    db.conn.execute(
        OLD_PROVENANCE_INSERT, (eid, 1, cid, "mini-worker", None, "summary", "s:1", None, "ab", 10, 0, now)
    )
    assert db.one("SELECT kind, model FROM engine_usage")[:] == ("triage_mail", None)
    assert db.one("SELECT source_kind FROM context_provenance")[0] == "summary"
    assert db.query("PRAGMA foreign_key_check") == []
