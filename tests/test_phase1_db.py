"""Phase 1 storage: migrations, WAL, coexistence with harbor-merge tables, topic mapping, restart."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from phase1_helpers import AUTH, Harness

from agent_harbor.db.repository import Database, migration_files

ROOT = Path(__file__).resolve().parents[1]


def test_migrations_numbered_idempotent_and_wal(tmp_path):
    db = Database(tmp_path / "agent.sqlite")
    assert db.migrate() == [v for v, _, _ in migration_files()]
    assert db.migrate() == []
    assert db.one("PRAGMA journal_mode")[0] == "wal"
    tables = {r[0] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in (
        "conversation",
        "session",
        "message",
        "task",
        "execution",
        "telegram_update",
        "outbound_message",
        "audit_event",
        "agent",
        "topic",
        "schema_migration",
    ):
        assert t in tables


def test_coexists_with_harbor_merge_schema(tmp_path):
    path = tmp_path / "agent.sqlite"
    con = sqlite3.connect(path)
    con.executescript((ROOT / "gateway" / "schema_agent.sql").read_text())
    con.close()
    db = Database(path)
    db.migrate()
    db.close()
    con = sqlite3.connect(path)  # harbor-merge re-applies its schema on every start
    con.executescript((ROOT / "gateway" / "schema_agent.sql").read_text())
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"change_request", "review", "merge_audit", "task", "conversation"} <= tables


def test_topic_mapping_roundtrip(tmp_path):
    h = Harness(tmp_path)
    h.db.save_topic(AUTH, "mac_mini", 42, "Mac mini", "mini-worker")
    h.db.save_topic(AUTH, "macbook", 43, "MacBook Pro", "macbook-worker")
    h = h.reopen()
    assert h.db.topic_by_thread(AUTH, 42)["topic_key"] == "mac_mini"
    assert h.db.topic_by_key(AUTH, "macbook")["message_thread_id"] == 43
    assert h.service.topic_for(AUTH, 43).target == "macbook-worker"
    assert h.service.topic_for(AUTH, None).key == "general"
    assert h.service.topic_for(AUTH, 999).key == "general"


async def test_restart_recovers_conversations(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("first question", thread_id=topics["mac_mini"])
    conv = h.db.conversation_for(AUTH, topics["mac_mini"], "mac_mini", "Mac mini", "mini-worker")
    with h.db.tx() as c:  # a session recorded before the "crash"
        h.db._store_session(c, conv["conversation_id"], "mini-worker", "sess-1", "opus")
    h2 = h.reopen()
    again = h2.db.conversation_for(AUTH, topics["mac_mini"], "mac_mini", "Mac mini", "mini-worker")
    assert again["conversation_id"] == conv["conversation_id"]
    assert h2.db.active_session(conv["conversation_id"], "mini-worker")["session_id"] == "sess-1"
    assert "first question" in h2.service.history_text(AUTH, topics["mac_mini"])
    # the queued task survived and is leasable after the restart
    c = h2.register("a1" * 32)
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["prompt"] == "first question" and lease["session_id"] == "sess-1"


async def test_crash_mid_update_is_reprocessed_on_restart(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    # simulate: update stored, then the process died before processing it
    from phase1_helpers import msg_update

    u = msg_update(h.bot, 900, "lost?", thread_id=topics["mac_mini"])
    import json

    h.db.record_update(900, "message", AUTH, AUTH, json.dumps(u.to_dict()))
    h2 = h.reopen()
    assert await h2.gw.recover() == 1
    assert h2.db.one("SELECT status FROM telegram_update WHERE update_id=900")[0] == "processed"
    assert h2.db.one("SELECT prompt FROM task WHERE source_update_id=900")[0] == "lost?"
    assert await h2.gw.recover() == 0
