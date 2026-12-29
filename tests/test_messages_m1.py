"""Task 0106 (M1): text messages reader, probe, watcher, self-check and the messages_schema /
messages_scan previews (the design notes, 4.4, 4.6; acceptance 1-5 of section 14).

Every chat.db here is a fixture built in tmp_path with the design 1.5 schema; nothing reads
~/Library. The worker's Contacts lookup, `pgrep Messages` and `open -a Messages` are replaced.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from phase1_helpers import MINI_TOKEN, Harness

from agent_harbor import messages_watch as MW
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import switches as SW
from agent_harbor.connectors import messages_store as MS
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import engine_messages as EM

IN_COORDINATOR = MS._in_coordinator  # the real check (the autouse fixture replaces it)

APPLE = 978307200
SCOPE, PERSON = "personal:p1", "p1"
ANDY = "+15125550101"
STRANGER = "+15125550199"

SCHEMA = """
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, country TEXT,
    service TEXT NOT NULL, uncanonicalized_id TEXT, person_centric_id TEXT);
CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER,
    chat_identifier TEXT, service_name TEXT, display_name TEXT, is_filtered INTEGER DEFAULT 0);
CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, {text} TEXT,
    attributedBody BLOB, handle_id INTEGER DEFAULT 0, service TEXT, date INTEGER,
    is_from_me INTEGER DEFAULT 0,
    associated_message_type INTEGER DEFAULT 0, associated_message_guid TEXT,
    cache_has_attachments INTEGER DEFAULT 0, is_read INTEGER DEFAULT 0);
CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, message_id));
CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER, UNIQUE (chat_id, handle_id));
CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, filename TEXT,
    mime_type TEXT, transfer_name TEXT, total_bytes INTEGER DEFAULT 0);
CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER,
    UNIQUE (message_id, attachment_id));
"""


def adate(unix: float) -> int:
    return int((unix - APPLE) * 1e9)  # nanoseconds since 2001 (recent macOS)


def tsblob(s: str) -> bytes:
    """A minimal typedstream NSAttributedString as Messages writes it."""
    b = s.encode()
    ln = bytes([len(b)]) if len(b) < 0x80 else b"\x81" + len(b).to_bytes(2, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08"
        b"NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + ln + b + b"\x86\x84\x02iI\x01"
    )


class ChatDB:
    def __init__(self, path: Path, text_col: str = "text"):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA.format(text=text_col))
        self.text_col = text_col
        self.n = 0
        self.handles: dict[str, int] = {}
        self.chats: dict[str, int] = {}

    def handle(self, hid: str) -> int:
        if hid not in self.handles:
            cur = self.conn.execute("INSERT INTO handle (id, service) VALUES (?, 'iMessage')", (hid,))
            self.handles[hid] = cur.lastrowid
        return self.handles[hid]

    def chat(self, guid: str, members: list[str], name: str | None = None) -> int:
        if guid not in self.chats:
            cur = self.conn.execute(
                "INSERT INTO chat (guid, chat_identifier, service_name, display_name) VALUES (?,?,?,?)",
                (guid, guid.split(";")[-1], "iMessage", name),
            )
            self.chats[guid] = cur.lastrowid
            for m in members:
                self.conn.execute(
                    "INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (?,?)",
                    (cur.lastrowid, self.handle(m)),
                )
        return self.chats[guid]

    def msg(
        self,
        sender: str,
        text: str | None = "hi",
        *,
        body=None,
        from_me=0,
        assoc=0,
        when=None,
        group: str | None = None,
        attachments=(),
        service="iMessage",
    ) -> int:
        self.n += 1
        guid = f"G-{self.n:05d}"
        chat_guid = group or f"iMessage;-;{sender}"
        cid = self.chat(chat_guid, [sender], name="Familia" if group else None)
        h = 0 if from_me else self.handle(sender)
        cur = self.conn.execute(
            f"INSERT INTO message (guid, {self.text_col}, attributedBody, handle_id, service, date,"
            " is_from_me,"
            " associated_message_type, cache_has_attachments) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                guid,
                text,
                body,
                h,
                service,
                adate(when or time.time()),
                from_me,
                assoc,
                1 if attachments else 0,
            ),
        )
        mid = cur.lastrowid
        self.conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (?,?)", (cid, mid))
        for i, (mime, name) in enumerate(attachments):
            a = self.conn.execute(
                "INSERT INTO attachment (guid, mime_type, transfer_name, total_bytes) VALUES (?,?,?,?)",
                (f"A-{mid}-{i}", mime, name, 1234),
            )
            self.conn.execute(
                "INSERT INTO message_attachment_join (message_id, attachment_id) VALUES (?,?)",
                (mid, a.lastrowid),
            )
        self.conn.commit()
        return mid


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    p = tmp_path / "awareness.json"
    # everything on except F2/F3 (0117: a failed watch run would otherwise queue a replan step
    # ahead of the next watch lease; their suites test that path)
    p.write_text('{"replan": false, "job_repair": false}')
    SW.set_path(p)
    # the test process imports the coordinator; the worker never does (guard tested on its own)
    monkeypatch.setattr(MS, "_in_coordinator", lambda: False)
    # M2 0108 shipped: this suite keeps testing M1's own path without M2's triage (and reply check);
    # tests/test_messages_m2.py covers the hand-off with M2 in place
    import agent_harbor.messages as M2

    monkeypatch.setattr(M2, "triage_items", None)
    monkeypatch.setattr(M2, "check_replies", None)
    monkeypatch.setattr(EM, "messages_running", lambda: True)
    launched: list = []
    monkeypatch.setattr(EM, "launch_messages", lambda: launched.append(1))
    monkeypatch.setattr(EM, "_contacts", lambda vals: {ANDY: [{"id": "C1:ABPerson", "name": "Andy"}]})
    for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.delenv(k, raising=False)
    yield launched
    SW._DEFAULT = None


def state(tmp_path) -> Path:
    return tmp_path / "engine"


def gate(tmp_path, db: ChatDB) -> None:
    r = MS.schema_check(db.path, state_dir=state(tmp_path))
    assert r.ok, r.text


class Rig:
    def __init__(self, tmp: Path, monkeypatch, db: ChatDB):
        self.tmp = tmp
        self.h = Harness(tmp)
        self.db = db
        monkeypatch.setenv("HARBOR_MESSAGES_DB", str(db.path))
        with self.h.db.tx() as c:
            c.execute(
                "INSERT INTO profile_person (person, created_at) VALUES (?, ?)", (PERSON, self.h.db.now())
            )
        self.job_id = MW.create_job(self.h.db, caller="shelly", scope=SCOPE, owner=PERSON, tz="UTC")
        self.s = W.EngineSettings(
            helper=tmp / "no-helper",
            state_dir=state(tmp),
            connectors=tmp / "engine-connectors.json",
            memory_gate=False,
        )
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

    def run(self):
        self.h.clock.advance(180)
        tids = MW.probe_tick(self.h.service, self.h.clock.t)
        assert len(tids) == 1
        lease = self.c.post("/v1/lease/next").json()["task"]
        eng = lease["engine"]
        res = W.run_engine_task(None, lease, "mini", settings=self.s)
        eid, fence = lease["execution_id"], lease["fencing_token"]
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
        return eng, res, json.loads(res.result)["engine"]

    def cursor(self):
        return self.h.db.one("SELECT * FROM watch_cursor WHERE job_id=?", (self.job_id,))

    def count(self, table: str) -> int:
        return self.h.db.one(f"SELECT COUNT(*) FROM {table}")[0]


# ---- pure helpers ----------------------------------------------------------------------------------


def test_decoder_dates_and_handles():
    assert MS.decode_attributed_body(tsblob("hola")) == "hola"
    long = "x" * 300 + " ñ 🙂"
    assert MS.decode_attributed_body(tsblob(long)) == long  # 0x81 two-byte length
    assert MS.decode_attributed_body(b"garbage") is None
    assert MS.decode_attributed_body(tsblob("hola")[:-12]) is None  # cut: length past the end
    assert MS.message_text(None, b"\x00\x01NSString\x01\x94\x84\x01+\x05\xff\xfe\xff\xfe\xff") == (
        MS.UNREADABLE,
        "unreadable",
    )
    assert MS.message_text(None, None) == ("", "empty")
    t = 1_800_000_000
    assert MS.to_unix(adate(t)) == pytest.approx(t, abs=1)
    assert MS.to_unix(t - APPLE) == t  # seconds on old macOS
    assert MS.normalize_handle("(512) 555-0101") == ANDY
    assert MS.normalize_handle("Andy@iCloud.com") == "andy@icloud.com"
    assert MS.normalize_handle("12345") == "12345" and MS.is_short_code("12345")
    assert EM.looks_like_code("Your verification code is 482913")
    assert EM.looks_like_code("Tu código es 1234") and not EM.looks_like_code("see you at 1830 ok")


# ---- reader: gate, read-only, guards -----------------------------------------------------------------


def test_reader_refuses_before_a_schema_check_passes(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY)
    with pytest.raises(MS.MessagesStoreNotChecked):
        MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))
    with pytest.raises(MS.MessagesStoreNotChecked):
        MS.replied_since(PERSON, SCOPE, "g", 0, path=db.path, state_dir=state(tmp_path))
    r = MS.schema_check(db.path, state_dir=state(tmp_path))
    assert r.ok and r.data["tables"]["message"] and not r.data["problems"]
    assert MS.gate_passed(state(tmp_path))["ok"] is True
    assert MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path)).ok
    with pytest.raises(ValueError):
        MS.scan("", SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))  # person required


def test_the_connection_is_read_only_and_the_file_is_never_written(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY)
    db.conn.close()
    before = db.path.read_bytes()
    conn = MS._connect(db.path)
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO handle (id, service) VALUES ('x', 'SMS')")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE message SET is_read=1")
    finally:
        conn.close()
    gate(tmp_path, db)
    MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))
    # the database file is byte for byte the same (a WAL reader may create the -shm index only)
    assert db.path.read_bytes() == before
    wal = db.path.with_name("chat.db-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    src = Path(MS.__file__).read_text()
    assert "immutable=1" not in src.replace("NO `immutable=1`", "").replace("`immutable=1` fallback", "")


def test_never_opened_from_the_coordinator_or_over_ssh(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    gate(tmp_path, db)
    monkeypatch.setattr(MS, "_in_coordinator", lambda: True)
    with pytest.raises(MS.MessagesStoreRefused):
        MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))
    assert not MS.schema_check(db.path, state_dir=state(tmp_path)).ok
    monkeypatch.setattr(MS, "_in_coordinator", lambda: False)
    monkeypatch.setattr(MS, "LIBRARY", tmp_path)  # pretend the fixture sits under ~/Library
    monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 5 6.7.8.9 22")
    with pytest.raises(MS.MessagesStoreRefused):
        MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))
    # the real check: the coordinator really imports this module name (the worker never does)
    import agent_harbor.coordinator.service  # noqa: F401

    assert IN_COORDINATOR() is True
    # coordinator-side code never names the reader or the worker step at import level
    for mod in ("messages_watch.py", "engine/email_path.py", "coordinator/service.py"):
        src = (Path(MW.__file__).parent / mod).read_text()
        top = [ln for ln in src.splitlines() if ln.startswith(("import ", "from "))]
        assert not any("messages_store" in ln or "engine_messages" in ln for ln in top), mod
    code = [ln for ln in Path(MW.__file__).read_text().splitlines() if "import" in ln]
    assert not any("messages_store" in ln for ln in code)  # only preview_run imports the worker step


# ---- acceptance 1: first run is a silent baseline ----------------------------------------------------


def test_first_run_on_500_messages_is_a_silent_baseline(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    now = time.time()
    for i in range(500):
        db.msg(ANDY if i % 2 else STRANGER, f"old text {i}", from_me=i % 7 == 0, when=now - 3600 * (500 - i))
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    eng, res, rep = rig.run()
    assert eng["mode"] == "messages" and eng["person"] == PERSON and eng["scope"] == SCOPE
    assert eng["cursor"] is None and res.ok and rep["baseline"] is True
    cur = rig.cursor()
    assert cur["mail_rowid"] == 500 and cur["source"] == "messages" and cur["store_file_id"]
    assert rep["texts"] == [] and rig.count("seen_item") == 0 and rig.count("signal") == 0
    assert rig.count("text_chat") == 0 and rig.count("text_handle") == 0
    assert "old text" not in res.result
    run = rig.h.db.one("SELECT state FROM job_run WHERE job_id=? ORDER BY run_id DESC", (rig.job_id,))
    assert run["state"] == "ok"
    # the next run sees nothing new
    eng, res, rep = rig.run()
    assert eng["cursor"]["last_rowid"] == 500 and rep["baseline"] is False and rep["texts"] == []


# ---- acceptance 2: filters; the code text appears nowhere ------------------------------------------


def test_tapbacks_own_messages_and_codes_are_filtered_and_the_code_appears_nowhere(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY, "before")
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    rig.run()  # baseline at 1
    db.msg(ANDY, "Loved “before”", assoc=2000)  # tapback
    db.msg(ANDY, "on my way", from_me=1)  # his own
    db.msg("12345", "Your verification code is 482913. Do not share it.", service="SMS")
    db.msg(STRANGER, "Tu código es 771234")
    db.msg(ANDY, "Do you pick up the kids?")
    db.msg(STRANGER, None, body=b"", attachments=[("image/jpeg", "IMG_1.jpg")])
    eng, res, rep = rig.run()
    assert res.ok and rep["skipped"] == 2
    by = {m["guid"]: m for m in rep["texts"]}
    assert len(by) == 4  # tapback and own message never returned
    states = sorted((m["sender_kind"], m["state"], m.get("reason")) for m in by.values())
    assert states == [
        ("contact", "untriaged", None),  # M2 not shipped: seen, never triaged later
        ("short_code", "filtered", "code"),
        ("unknown", "filtered", "attachment_only"),
        ("unknown", "filtered", "code"),
    ]
    andy = next(m for m in by.values() if m["sender_kind"] == "contact")
    assert andy["contact_name"] == "Andy" and andy["handle"] == ANDY and "text" not in andy
    blob = res.result + caplog.text + json.dumps([dict(r) for r in rig.h.db.query("SELECT * FROM task")])
    blob += json.dumps([dict(r) for r in rig.h.db.query("SELECT * FROM execution")], default=str)
    for digits in ("482913", "771234"):
        assert digits not in blob
    assert "pick up the kids" not in blob  # no text is stored or reported (design 3.5)
    assert rig.count("seen_item") == 4 and rig.count("signal") == 0
    seen = {r["state"] for r in rig.h.db.query("SELECT state FROM seen_item")}
    assert seen == {"filtered", "untriaged"}
    h = {r["handle"]: r for r in rig.h.db.query("SELECT * FROM text_handle")}
    assert h[ANDY]["sender_kind"] == "contact" and h[ANDY]["contact_name"] == "Andy"
    assert h["12345"]["sender_kind"] == "short_code" and h[STRANGER]["sender_kind"] == "unknown"
    chats = {
        r["chat_guid"]: r
        for r in rig.h.db.query("SELECT * FROM text_chat WHERE person=? AND scope=?", (PERSON, SCOPE))
    }
    assert chats[f"iMessage;-;{ANDY}"]["kind"] == "direct" and chats[f"iMessage;-;{ANDY}"]["last_inbound_at"]
    assert rig.cursor()["mail_rowid"] == db.n


def test_items_are_handed_to_the_m2_triage_hook_with_text_and_context(tmp_path, monkeypatch):
    import types

    got: list = []
    fake = types.ModuleType("agent_harbor.messages")
    fake.triage_items = lambda cfg, eng, items, tick: got.extend(items) or {"items": {}, "proposals": []}
    records: list = []
    fake.record_triage = lambda co, job, person, scope, rep: records.append(
        (person, scope, len(rep["texts"]))
    )
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY, "earlier question")
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    rig.run()
    monkeypatch.setitem(__import__("sys").modules, "agent_harbor.messages", fake)
    db.msg(ANDY, "yes", from_me=1)
    db.msg(ANDY, None, body=tsblob("¿Recoges a los niños?"), group="iMessage;+;chat123")
    db.msg(ANDY, "corrupt", body=None)
    db.conn.execute(
        "UPDATE message SET text=NULL, attributedBody=? WHERE ROWID=?", (b"NSString\x01+\xff", db.n)
    )
    db.conn.commit()
    eng, res, rep = rig.run()
    assert [i["key"] for i in got] == ["t1", "t2"]
    g = got[0]
    assert g["text"] == "¿Recoges a los niños?" and g["is_group"] and g["group_name"] == "Familia"
    assert g["sender_kind"] == "contact" and g["participant_names"] == {ANDY: "Andy"}
    assert got[1]["text"] == MS.UNREADABLE and got[1]["text_state"] == "unreadable"
    assert g["context"] == []  # first message of the group chat
    ctx = [(c["from_me"], c["text"]) for c in got[1]["context"]]
    assert ctx == [(False, "earlier question"), (True, "yes")]  # both directions, oldest first
    assert all(m["state"] == "new" for m in rep["texts"]) and "Recoges" not in res.result
    assert records == [(PERSON, SCOPE, 2)]


# ---- acceptance 3: attributedBody --------------------------------------------------------------------


def test_attributed_body_only_is_decoded_and_a_corrupt_blob_is_not_guessed(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY, None, body=tsblob("solo en attributedBody"))
    db.msg(ANDY, None, body=b"\x04\x0bstreamtyped NSString \x01+\x81\xff\xff")  # length past the end
    gate(tmp_path, db)
    items = MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path)).data["items"]
    assert items[0]["text"] == "solo en attributedBody" and items[0]["text_state"] == "ok"
    assert items[1]["text"] == "(text could not be read)" and items[1]["text_state"] == "unreadable"
    long = MS.scan(PERSON, SCOPE, after_rowid=0, path=db.path, state_dir=state(tmp_path))
    assert all(len(i["text"]) <= MS.TEXT_CAP for i in long.data["items"])


# ---- acceptance 4: schema mismatch -------------------------------------------------------------------


def test_schema_mismatch_fails_closed_with_an_incident_and_no_scan(tmp_path, monkeypatch):
    good = ChatDB(tmp_path / "chat.db")
    good.msg(ANDY, "a")
    rig = Rig(tmp_path, monkeypatch, good)
    gate(tmp_path, good)
    rig.run()  # baseline
    good.msg(ANDY, "b")
    good.conn.execute("ALTER TABLE message RENAME COLUMN text TO body_text")  # Apple renamed it
    good.conn.commit()
    eng, res, rep = rig.run()
    assert not res.ok and rep["incident"]["kind"] == "format_changed" and rep["texts"] == []
    assert MS.gate_passed(state(tmp_path)) is None  # gate closed until the preview passes again
    inc = rig.h.db.one("SELECT * FROM incident WHERE service='harbor_messages'")
    assert inc is not None and "Messages database format changed" in inc["title"]
    assert rig.cursor()["mail_rowid"] == 1 and rig.count("seen_item") == 0
    eng, res, rep = rig.run()  # next run: the gate refuses, nothing read
    assert res.ok and rep["gate"] == "schema_not_checked" and rig.cursor()["mail_rowid"] == 1
    r = MS.schema_check(good.path, state_dir=state(tmp_path))
    assert not r.ok and "message lacks text" in r.text


# ---- acceptance 5: file identity change ----------------------------------------------------------------


def test_file_identity_change_rescans_24h_with_guid_dedupe_and_no_double_rows(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    now = time.time()
    db.msg(ANDY, "two days ago", when=now - 48 * 3600)
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    rig.run()  # baseline at 1
    db.msg(ANDY, "an hour ago", when=now - 3600)
    db.msg(STRANGER, "half an hour ago", when=now - 1800)
    _, _, rep = rig.run()
    assert len(rep["texts"]) == 2 and rig.count("seen_item") == 2
    old_id = rig.cursor()["store_file_id"]
    # Messages rebuilt the database: same rows (same guids), new file, one more text
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.conn.close()
    copy = tmp_path / "rebuilt.db"
    shutil.copy(db.path, copy)
    for p in tmp_path.glob("chat.db*"):
        p.unlink()
    copy.rename(db.path)
    db.conn = sqlite3.connect(db.path)
    db.msg(ANDY, "new after rebuild", when=now - 60)
    eng, res, rep = rig.run()
    assert res.ok and rep["rescan"] is True and rig.cursor()["store_file_id"] != old_id
    assert len(eng["seen"]) == 2  # the last 26 h of seen keys travel in the lease
    guids = [m["guid"] for m in rep["texts"]]
    assert guids == ["G-00004"]  # the 2 seen ones deduped; the 48 h old one is out of the window
    assert rig.count("seen_item") == 3 and rig.count("signal") == 0
    assert rig.cursor()["mail_rowid"] == 4
    # a cursor above the highest ROWID also rescans
    d = MS.scan(PERSON, SCOPE, after_rowid=99, path=db.path, state_dir=state(tmp_path), seen=["msg:G-00004"])
    assert d.data["rescan"] and [i["guid"] for i in d.data["items"]] == ["G-00002", "G-00003"]


# ---- self-check (4.6) ----------------------------------------------------------------------------------


def test_self_check_stale_database_with_messages_not_running(tmp_path, monkeypatch, env):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY, "old", when=time.time() - 72 * 3600)
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    monkeypatch.setattr(EM, "messages_running", lambda: False)
    eng, res, rep = rig.run()
    assert not res.ok and rep["incident"]["kind"] == "self_check" and env == [1]  # Messages started
    assert rig.cursor() is None  # no baseline taken during a failed self-check
    inc = rig.h.db.one("SELECT * FROM incident WHERE service='harbor_messages'")
    assert inc is not None and "self-check" in inc["title"]
    monkeypatch.setattr(EM, "messages_running", lambda: True)  # a quiet period while running: fine
    eng, res, rep = rig.run()
    assert res.ok and rep["baseline"] and rig.cursor()["mail_rowid"] == 1


def test_daily_account_check_signed_out_is_an_incident_and_blocks_sending(tmp_path, monkeypatch):
    from agent_harbor.engine import executor as X

    class Helper:
        def __init__(self, accounts, ok=True):
            self.r = X.HelperResult(0 if ok else 2, {"ok": ok, "accounts": accounts})
            self.n = 0

        def call(self, group, cmd, params):
            assert (group, cmd) == ("messages", "status")
            self.n += 1
            return self.r

    assert EM.account_status(Helper([], ok=False))["state"] == "unavailable"  # helper 1.4: no incident
    good = [
        # the helper's real keys (actions.swift account_list): service_type, connection_status
        {
            "service_type": "iMessage",
            "enabled": True,
            "connection_status": "connected",
            "description": "me@icloud.com",
        },
        {"service_type": "SMS", "enabled": True, "connection_status": "connected"},
    ]
    assert EM.account_status(Helper(good)) == {"state": "ok", "imessage": 1, "sms": True}
    assert EM.account_status(Helper(good), "other@icloud.com")["state"] == "signed_out"
    # task 0143: Messages could not read the connection status: unknown, not signed out
    unreadable = [
        {
            "service_type": "iMessage",
            "enabled": True,
            "connection_status": "",
            "unreadable": "connection status -10000; ",
        }
    ]
    st = EM.account_status(Helper(unreadable))
    assert st["state"] == "unavailable" and "-10000" in st["error"]
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY)
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    out = Helper([{"service_type": "iMessage", "enabled": True, "connection_status": "disconnected"}])
    real = EM.run_messages
    monkeypatch.setattr(EM, "run_messages", lambda cfg, eng, s, tick: real(cfg, eng, s, tick, helper=out))
    eng, res, rep = rig.run()
    assert eng["account_check"] is True and not res.ok and rep["account"]["state"] == "signed_out"
    inc = rig.h.db.one("SELECT * FROM incident WHERE service='harbor_messages'")
    assert "not signed in as you" in inc["title"]
    with rig.h.db.tx() as c:
        assert MW.send_blocked(c, rig.job_id) is True
    eng, res, rep = rig.run()
    assert eng["account_check"] is False and out.n == 1  # once a day
    assert res.ok and rep["baseline"]


# ---- switches, settings, hard off, quiet re-entry ------------------------------------------------------


def test_switch_setting_and_hard_off_stop_the_reader(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(ANDY)
    rig = Rig(tmp_path, monkeypatch, db)
    gate(tmp_path, db)
    (tmp_path / "engine-connectors.json").write_text(json.dumps({"messages_read": False}))
    eng, res, rep = rig.run()
    assert res.ok and rep["gate"] == "hard_off" and rig.cursor() is None
    (tmp_path / "engine-connectors.json").unlink()
    with rig.h.db.tx() as c:  # his row (the setting_change id is not checked on read)
        c.execute(
            "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
            " VALUES (?,?,?,?,1,1,?)",
            (PERSON, SCOPE, "access.messages.read", json.dumps("off"), rig.h.db.now()),
        )
    eng, res, rep = rig.run()
    assert eng["mode"] == "closed" and "access.messages.read off" in eng["decision"]
    assert rig.cursor() is None


def test_probe_tick_never_runs_two_at_once_and_the_job_is_idempotent(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    rig = Rig(tmp_path, monkeypatch, db)
    assert MW.create_job(rig.h.db, caller="shelly", scope=SCOPE, owner=PERSON, tz="UTC") is None
    job = rig.h.db.one("SELECT * FROM job WHERE job_id=?", (rig.job_id,))
    assert job["next_run_at"] is None and job["kind"] == "watch"
    assert len(MW.probe_tick(rig.h.service, rig.h.clock.t)) == 1
    rig.h.clock.advance(180)
    assert MW.probe_tick(rig.h.service, rig.h.clock.t) == []  # the first is still open


# ---- previews --------------------------------------------------------------------------------------------


def _preview(rig, monkeypatch, kind):
    from agent_harbor import cli

    monkeypatch.setenv("HARBOR_HOME", str(rig.h.cfg.home))
    monkeypatch.setenv("HARBOR_ENGINE_STATE_DIR", str(state(rig.tmp)))
    monkeypatch.setenv("HARBOR_ENGINE_CONNECTORS", str(rig.tmp / "engine-connectors.json"))
    rig.h.clock.advance(5)  # one result file per second
    assert cli.main(["awareness", "preview", "--scope", SCOPE, kind]) == 0
    lease = rig.c.post("/v1/lease/next").json()["task"]
    res = W.run_engine_task(None, lease, "mini")
    eid, fence = lease["execution_id"], lease["fencing_token"]
    r = rig.c.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": res.result},
    )
    assert r.status_code == 200
    files = sorted((rig.h.cfg.logs_dir / "preview").glob(f"{kind}-*.txt"))
    return files[-1].read_text()


def test_previews_schema_then_scan_counts_only_cursor_untouched(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    for i in range(5):
        db.msg(ANDY, f"private words {i}")
    rig = Rig(tmp_path, monkeypatch, db)
    assert PV.filled("messages_schema") and PV.filled("messages_scan")
    out0 = rig.h.db.one("SELECT COUNT(*) FROM outbound_message")[0]
    text = _preview(rig, monkeypatch, "messages_scan")
    assert "not read" in text and "schema check" in text  # gate closed before messages_schema
    text = _preview(rig, monkeypatch, "messages_schema")
    assert "messages_schema: OK" in text and "reader gate: open" in text and "private" not in text
    text = _preview(rig, monkeypatch, "messages_scan")
    assert "silent baseline" in text and "max ROWID 5" in text and "private" not in text
    assert rig.cursor() is None  # preview never moves the cursor
    rig.run()  # the watcher takes the baseline at 5
    db.msg(ANDY, "secret plan")
    db.msg("12345", "Your code is 99887766")
    text = _preview(rig, monkeypatch, "messages_scan")
    assert "2 incoming text(s)" in text and "code-like (filtered from strangers): 1" in text
    assert "secret" not in text and "99887766" not in text and ANDY not in text
    assert rig.cursor()["mail_rowid"] == 5 and rig.count("seen_item") == 0
    assert rig.h.db.one("SELECT COUNT(*) FROM outbound_message")[0] == out0
    assert rig.h.db.one("SELECT COUNT(*) FROM engine_usage")[0] == 0  # no model ran


def test_replied_since_returns_yes_no_and_time_never_text(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    t0 = time.time() - 600
    db.msg(ANDY, "question", when=t0)
    gate(tmp_path, db)
    g = f"iMessage;-;{ANDY}"
    r = MS.replied_since(PERSON, SCOPE, g, t0 - 1, path=db.path, state_dir=state(tmp_path))
    assert r.ok and r.data == {"replied": False, "at": None}
    db.msg(ANDY, "my answer", from_me=1, when=t0 + 60)
    r = MS.replied_since(PERSON, SCOPE, g, t0, path=db.path, state_dir=state(tmp_path))
    assert r.data["replied"] is True and r.data["at"] and "my answer" not in json.dumps(r.data)
