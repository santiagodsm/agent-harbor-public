"""W21 (task 0055): email attachments and web downloads into the file pipeline with a matter link,
and the filing row inside the matter card (the design notes, 8.2; OPERATIONS 30).

What can break or touches security:
- the intake refuses programs, scripts, web pages, archives, empty and oversized files, and any
  name or declared MIME type that disagrees with the real content; it never runs anything, stages
  0600 on the internal disk, and never makes a file look trusted;
- hand-offs are idempotent and land in harbor-files as UNTRUSTED (W9 policy);
- the worker takes attachments only of the emails worth acting on, within the caps, and notes the
  refused ones;
- the coordinator links the catalog file to the matter (agent.sqlite) and tags it `matter:<id>`
  (files.sqlite, kept across proposals), waits for a matter still being opened, falls back to a
  plain file card, and the matter card's [OK] / [Change] work only for the owner.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import stat
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from files_helpers import TOKENS, Env
from phase1_helpers import AUTH, STRANGER, Harness
from telegram import Update
from test_mail_store import ACC, Store

from agent_harbor.connectors import mail_store as MS
from agent_harbor.coordinator.files_client import FilesClient
from agent_harbor.coordinator.files_handoff import FilesSettings
from agent_harbor.engine import file_intake as FI
from agent_harbor.engine import matters as M
from agent_harbor.engine import probe_mail as P
from agent_harbor.files import catalog
from agent_harbor.files import exit as fexit
from agent_harbor.files.api import create_app
from agent_harbor.files.callers import TokenRegistry
from agent_harbor.files.lanes import policy
from agent_harbor.gateway import matter_files as MF
from agent_harbor.worker import engine_email as W

PDF = b"%PDF-1.4\n" + b"explanation of benefits claim 4471\n" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
TZ = "America/Denver"


def _docx(macro: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document/>")
        if macro:
            z.writestr("word/vbaProject.bin", b"\x00\x01")
    return buf.getvalue()


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.txt", "hello")
    return buf.getvalue()


def _file(tmp: Path, name: str, data: bytes) -> Path:
    d = tmp / "src"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(data)
    return p


# ---- intake rules ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,data,declared,why",
    [
        ("EOB.pdf", b"MZ\x90\x00" + b"\x00" * 100, "application/pdf", "program"),
        ("run.pdf", b"#!/bin/sh\nrm -rf ~\n", None, "program"),
        ("invoice.exe", PDF, None, "never taken"),
        ("setup.dmg", PDF, None, "never taken"),
        ("page.pdf", b"<!DOCTYPE html><html><script>x</script>", None, "web page"),
        ("notes.txt", b"hello <script>alert(1)</script>", None, "web page"),
        ("statement.pdf", _docx(), None, "name says .pdf"),
        ("photo.pdf", PNG, "application/pdf", "name says .pdf"),
        ("photo", PNG, "application/pdf", "declared as application/pdf"),
        ("bundle.zip", _zip(), None, "archives"),
        ("statement.xlsx", _zip(), None, "archives"),
        ("report.docx", _docx(macro=True), None, "macros"),
        ("report.docm", _docx(), None, "never taken"),
        ("blob.bin", b"\x00\x01\x02\x03" * 50, None, "unknown content"),
        ("empty.pdf", b"", None, "empty"),
        ("x.pdf", PDF, "text/html", "never taken"),
    ],
)
def test_intake_refuses_what_must_never_reach_the_pipeline(tmp_path, name, data, declared, why):
    home = tmp_path / "home"
    res = FI.hand_in(
        home, _file(tmp_path, name, data), channel="mail", original_name=name, declared_type=declared
    )
    assert res.state == "refused" and why in res.reason, res
    assert not (home / "spool").exists() and not (home / "tmp").exists()  # nothing staged


def test_intake_accepts_documents_with_generic_mime_and_caps(tmp_path):
    home = tmp_path / "home"
    for name, data, declared in (
        ("EOB-4471.pdf", PDF, "application/octet-stream"),
        ("scan.png", PNG, "image/png"),
        ("report.docx", _docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("dates.csv", b"fecha,monto\n2026-10-01,12.50\n", "text/csv"),
        ("noext", PDF, None),
    ):
        res = FI.hand_in(
            home, _file(tmp_path, name, data), channel="web", original_name=name, declared_type=declared
        )
        assert res.state == "handed", (name, res)
    big = _file(tmp_path, "big.pdf", PDF)
    assert "too large" in FI.hand_in(home, big, channel="web", original_name="big.pdf", max_bytes=100).reason
    logo = FI.hand_in(home, _file(tmp_path, "logo.png", PNG), channel="mail", original_name="logo.png",
                      declared_type="image/png", inline=True)  # fmt: skip
    assert logo.state == "refused" and "inline" in logo.reason
    link = tmp_path / "src" / "link.pdf"
    link.symlink_to(tmp_path / "src" / "EOB-4471.pdf")
    assert FI.hand_in(home, link, channel="web", original_name="link.pdf").reason == "not a regular file"
    with pytest.raises(ValueError):
        FI.hand_in(home, big, channel="telegram", original_name="big.pdf")  # never the trusted channel
    vol = FI.hand_in(Path("/Volumes/HomeData/agent-harbor"), big, channel="web", original_name="b.pdf")
    assert vol.state == "refused" and "internal disk" in vol.reason


def test_hand_in_stages_privately_writes_link_and_handoff_once(tmp_path):
    home = tmp_path / "home"
    src = _file(tmp_path, "EOB-4471.pdf", PDF)
    res = FI.hand_in(
        home,
        src,
        channel="mail",
        original_name="../../EOB-4471.pdf",
        declared_type="application/pdf",
        item="mail:<claim@insurer>",
        label="Claim 4471",
        source={"message_id": "<claim@insurer>", "sender_id": "claims@insurer.example", "caption": "x"},
    )
    assert res.state == "handed" and res.handoff.startswith("mail-") and res.name == "EOB-4471.pdf"
    ho = json.loads((home / "spool/files-in/pilot" / f"{res.handoff}.json").read_text())
    payload = Path(ho["file"])
    assert payload.parent == home / "tmp" / "mail" and payload.read_bytes() == PDF
    assert stat.S_IMODE(payload.stat().st_mode) == 0o600  # never executable
    assert ho["caller"] == "pilot" and ho["scope"] == "personal" and ho["intent"] == "archive"
    assert ho["source"]["channel"] == "mail" and "caption" not in ho["source"]
    assert not policy.is_trusted(ho["source"]["channel"], ho["source"].get("sender_id"))
    assert not policy.is_trusted(ho["source"]["channel"], str(AUTH))  # even with his id: not telegram
    link = FI.read_link(home, res.handoff)
    assert (
        link["item"] == "email:<claim@insurer>"
        and link["matter"] is None
        and link["wait_until"] > time.time()
    )
    again = FI.hand_in(home, src, channel="mail", original_name="EOB-4471.pdf", item="mail:<claim@insurer>")
    assert again.state == "already" and again.handoff == res.handoff
    assert len(list((home / "spool/files-in/pilot").glob("*.json"))) == 1
    # the same bytes in a reply (another email) is another arrival, harbor-files dedupes it
    other = FI.hand_in(home, src, channel="mail", original_name="EOB-4471.pdf", item="email:<reply@insurer>")
    assert other.state == "handed" and other.handoff != res.handoff


def test_engine_package_stays_process_free_with_the_intake():
    import ast

    banned = {"subprocess", "multiprocessing", "socket", "urllib", "http", "httpx", "telegram", "pty"}
    tree = ast.parse(Path(FI.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not {a.name.split(".")[0] for a in node.names} & banned
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned


# ---- harbor-files: untrusted landing and the matter tag ----------------------------------------------


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


def test_handed_in_file_lands_untrusted_and_keeps_its_matter_tag(env, tmp_path):
    res = FI.hand_in(env.home, _file(tmp_path, "EOB.pdf", PDF), channel="mail", original_name="EOB.pdf",
                     item="email:<m@x>", source={"message_id": "<m@x>", "sender_id": "a@x"})  # fmt: skip
    env.svc.tick(now=0.0)
    f = env.db.one("SELECT * FROM file")
    s = env.db.one("SELECT * FROM file_source")
    assert f["status"] == "landed" and s["handoff_id"] == res.handoff and s["channel"] == "mail"
    assert not policy.is_trusted(s["channel"], s["sender_id"])
    fid = f["file_id"]
    assert catalog.link_matter(env.db, fid, 23, ("family/shared",)) is None  # other scope: not found
    assert catalog.link_matter(env.db, fid, 23, ("personal",))["added"] is True
    assert catalog.link_matter(env.db, fid, 23, ("personal",))["added"] is False  # idempotent
    with pytest.raises(ValueError):
        catalog.link_matter(env.db, fid, "23; DROP", ("personal",))
    # a proposal (and a change) rewrites the verdict tags but keeps the matter tag
    fexit.propose(env.p, fid, {"category": "health", "subject": "acme", "title": "EOB claim 4471",
                               "tags": ["matter:99", "eob"], "confidence": 0.9}, by="model")  # fmt: skip
    tags = {r["name"] for r in env.db.query("SELECT t.name FROM file_tag ft JOIN tag t USING (tag_id)")}
    assert tags == {"matter:23", "matter-99", "eob"}  # a verdict can never forge a matter tag
    fexit.decide(env.p, _caller(env), fid, "accept", {})
    hits = catalog.find(env.db, "matter 23", ("personal",))
    assert [h["file_id"] for h in hits] == [fid]


def _caller(env):
    from agent_harbor.files import callers

    return callers.get(env.db, "pilot")


async def test_link_endpoint_needs_the_caller_token_and_scope(env, tmp_path):
    FI.hand_in(env.home, _file(tmp_path, "EOB.pdf", PDF), channel="web", original_name="EOB.pdf")
    env.svc.tick(now=0.0)
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    app = create_app(env.svc, TokenRegistry(env.db, TOKENS.get))
    ok = FilesClient("http://t", TOKENS["tok-pilot"], transport=httpx.ASGITransport(app=app))
    fam = FilesClient("http://t", TOKENS["tok-family"], transport=httpx.ASGITransport(app=app))
    assert (await ok.link_matter(fid, 7))["tag"] == "matter:7"
    from agent_harbor.coordinator.files_client import FilesRefused

    with pytest.raises(FilesRefused) as e:
        await fam.link_matter(fid, 7)
    assert e.value.status == 403  # integration (wave B): linking is a write, caller `pilot` only


# ---- the worker: which attachments, caps, notes --------------------------------------------------------


def _probed(st: Store, rid: int, mid: str, box="INBOX") -> P.ProbedMessage:
    res = MS.scan([ACC], None, set(), mail_root=st.root)
    m = next(x for x in res.messages if x.message_id == mid)
    return P.ProbedMessage(m, "new")


def test_worker_hands_in_attachments_of_act_emails_only(tmp_path):
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    (home / "spool" / "files-in").mkdir(parents=True)
    s = W.EngineSettings(state_dir=tmp_path / "state", mail_root=tmp_path / "Mail", home=home)
    st = Store(tmp_path / "Mail")
    now = time.time()
    r1 = st.add(ACC, "INBOX", "<act@x>", received=now - 60, attachment=("EOB-4471.pdf", PDF))
    r2 = st.add(ACC, "INBOX", "<info@x>", received=now - 50, attachment=("news.pdf", PDF))
    r3 = st.add(ACC, "INBOX", "<bad@x>", received=now - 40, attachment=("invoice.pdf", b"MZ" + b"\x00" * 64))
    tl = [_probed(st, r1, "<act@x>"), _probed(st, r2, "<info@x>"), _probed(st, r3, "<bad@x>")]
    keys = {"<act@x>": "m1", "<info@x>": "m2", "<bad@x>": "m3"}
    items = [
        {"item": "m1", "relevance": "act"},
        {"item": "m2", "relevance": "info"},
        {"item": "m3", "relevance": "act"},
    ]
    # the pipeline is not installed: nothing is taken
    (home / "data").rmdir()
    assert W.hand_in_attachments({}, s, tl, items, keys) == []
    (home / "data").mkdir()
    (home / "data" / "files.sqlite").write_bytes(b"")
    out = W.hand_in_attachments({}, s, tl, items, keys)
    by = {o["message_id"]: o for o in out}
    assert set(by) == {"<act@x>", "<bad@x>"}  # info emails: not taken in the default mode
    assert by["<act@x>"]["state"] == "handed" and by["<bad@x>"]["state"] == "refused"
    assert "program" in by["<bad@x>"]["reason"]
    notes = FI.refused_notes(home)
    assert len(notes) == 1 and notes[0][1]["item"] == "email:<bad@x>" and notes[0][1]["name"] == "invoice.pdf"
    assert not list((s.state_dir / "attachments").iterdir())  # decode dirs removed
    assert W.hand_in_attachments({"attachments": "off"}, s, tl, items, keys) == []
    allm = W.hand_in_attachments({"attachments": "all"}, s, tl, items, keys)
    assert {o["message_id"]: o["state"] for o in allm}["<info@x>"] == "handed"
    assert {o["message_id"]: o["state"] for o in allm}["<act@x>"] == "already"


def test_mail_store_caps_are_applied_before_writing(tmp_path):
    st = Store(tmp_path / "Mail")
    st.add(ACC, "INBOX", "<big@x>", attachment=("big.pdf", PDF))
    (msg,) = MS.scan([ACC], None, set(), mail_root=st.root).messages
    dest = tmp_path / "d"
    dest.mkdir()
    (a,) = MS.save_attachments(msg.emlx_path, dest, mail_root=st.root, max_bytes=100)
    assert a["skipped"] == "too large" and "path" not in a and not list(dest.iterdir())
    (b,) = MS.save_attachments(msg.emlx_path, dest, mail_root=st.root, max_count=0)
    assert b["skipped"].startswith("too many")


# ---- the coordinator: matter link, filing row, buttons --------------------------------------------------


class World:
    def __init__(self, tmp: Path, env: Env):
        self.env = env
        self.h = Harness(tmp)
        self.h.clock.t = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)  # 20:00 Denver: not quiet hours
        self.h.service.cfg = dataclasses.replace(self.h.cfg, matters_tz=TZ)
        app = create_app(env.svc, TokenRegistry(env.db, TOKENS.get))
        settings = FilesSettings(home=env.home, caller="pilot", token=TOKENS["tok-pilot"])
        self.h.gw.files.configure(
            settings,
            FilesClient("http://files.test", TOKENS["tok-pilot"], transport=httpx.ASGITransport(app=app)),
        )
        self.m = M.Matters(self.h.db)

    def open(self, mid: str) -> int:
        ch = self.m.open(
            M.PERSONAL,
            title="Insurance claim 4471",
            actor="engine",
            origin=f"item:mail:{mid}",
            next_action_at=self.h.clock.t + timedelta(days=2),
            next_action="send the bill",
        )
        self.m.link(ch.matter_id, "email", mid, actor="engine", origin="test")
        return ch.matter_id

    async def cycle(self):
        self.env.svc.tick(now=0.0)
        await self.h.gw.files.tick()
        await self.h.gw.matters.deliver()
        await self.h.gw.flush_outbox()

    def card(self, matter_id: int) -> tuple[str, list[str]]:
        """The matter card's latest text and button data (post or edit)."""
        m = self.h.db.one("SELECT card_outbound_id FROM matter WHERE matter_id=?", (matter_id,))
        o = self.h.db.one("SELECT * FROM outbound_message WHERE id=?", (m[0],))
        edits = [
            d
            for e, d in self.h.bot.calls
            if e == "editMessageText" and d["message_id"] == o["telegram_message_id"]
        ]
        if edits:
            text, mk = edits[-1]["text"], edits[-1].get("reply_markup")
        else:
            text, mk = o["text"], o["reply_markup"]
        mk = json.loads(mk) if isinstance(mk, str) else mk
        if mk is not None and not isinstance(mk, dict):
            mk = mk.to_dict()
        return text, [b["callback_data"] for row in (mk or {}).get("inline_keyboard", []) for b in row]

    def press(self, data: str, user: int = AUTH) -> Update:
        uid = self.h.next_uid()
        return Update.de_json(
            {
                "update_id": uid,
                "callback_query": {
                    "id": f"cb{uid}",
                    "chat_instance": "ci",
                    "data": data,
                    "from": {"id": user, "is_bot": False, "first_name": "S"},
                    "message": {
                        "message_id": 5,
                        "date": 0,
                        "chat": {"id": user, "type": "private"},
                        "text": "x",
                        "message_thread_id": 501,
                    },  # fmt: skip
                },
            },
            self.h.bot,
        )


def _hand(w: World, tmp_path: Path, mid: str, name="EOB-4471.pdf", data=PDF):
    return FI.hand_in(w.env.home, _file(tmp_path, name, data), channel="mail", original_name=name,
                      item=f"email:{mid}", label="Claim 4471")  # fmt: skip


async def test_attachment_links_to_its_matter_and_the_card_shows_a_filing_row(tmp_path, env):
    w = World(tmp_path, env)
    matter = w.open("<claim@insurer>")
    await w.h.gw.matters.deliver()
    n_sent = len(w.h.bot.sent())
    res = _hand(w, tmp_path, "<claim@insurer>")
    await w.cycle()
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    link = w.h.db.one("SELECT * FROM matter_link WHERE matter_id=? AND kind='file'", (matter,))
    assert link["ref"] == str(fid) and link["label"] == "EOB-4471.pdf"
    tags = [r["name"] for r in env.db.query("SELECT t.name FROM file_tag ft JOIN tag t USING (tag_id)")]
    assert tags == [f"matter:{matter}"]
    assert len(w.h.bot.sent()) == n_sent  # no separate file card: it lives in the matter card
    text, btns = w.card(matter)
    assert "EOB-4471.pdf" in text and "reading it" in text
    fexit.propose(env.p, fid, {"category": "health", "subject": "acme-insurance", "title": "EOB 4471",
                               "doc_date": "2026-10-20", "confidence": 0.9}, by="model")  # fmt: skip
    await w.cycle()
    text, btns = w.card(matter)
    assert "EOB-4471.pdf → health/acme-insurance/2026" in text
    assert f"mf:y:{fid}" in btns and f"mf:c:{fid}" in btns
    # a stranger's tap does nothing
    await w.h.gw.handle_update(w.press(f"mf:y:{fid}", user=STRANGER))
    assert env.db.one("SELECT status FROM file")["status"] == "awaiting_confirm"
    # [OK] files it and the row says where
    assert await w.h.gw.handle_update(w.press(f"mf:y:{fid}")) == "processed"
    assert env.db.one("SELECT status FROM file")["status"] == "filed"
    await w.cycle()
    text, btns = w.card(matter)
    assert "EOB-4471.pdf filed in health/acme-insurance/2026" in text and not any(
        b.startswith("mf:") for b in btns
    )
    assert len(w.h.bot.sent()) == n_sent
    assert not list((env.cfg.spool_out / "pilot").glob("*.json"))  # every event consumed
    assert FI.read_link(env.home, res.handoff) is not None  # sidecar kept in done/ (30 days)


async def test_matter_not_open_yet_waits_then_plain_card_when_none(tmp_path, env):
    w = World(tmp_path, env)
    _hand(w, tmp_path, "<later@x>")
    await w.cycle()
    assert list((env.cfg.spool_out / "pilot").glob("*.json"))  # waiting for the email path's record
    assert not [s for s in w.h.bot.sent() if "EOB" in s["text"]]
    # the email path recorded the run and opened a matter: the file joins it
    matter = w.open("<later@x>")
    await w.cycle()
    assert w.h.db.one("SELECT ref FROM matter_link WHERE matter_id=? AND kind='file'", (matter,))
    # another email: recorded (mail_item) but no matter -> a regular file card, no orphan wait
    _insert_mail_item(w, "<nomatter@x>")
    _hand(w, tmp_path, "<nomatter@x>", name="receipt.pdf", data=PDF + b"other")
    await w.cycle()
    assert [s for s in w.h.bot.sent() if "receipt.pdf" in s["text"]]


def _insert_mail_item(w: World, mid: str) -> None:
    cols = {r[1]: r for r in w.h.db.conn.execute("PRAGMA table_info(mail_item)")}
    vals = {"item_id": 9000 + len(mid), "caller": "pilot", "scope": M.PERSONAL.scope, "owner": "owner",
            "job_id": 1, "account": ACC, "mailbox": "INBOX", "message_id": mid, "state": "triaged",
            "created_at": "2026-10-29T02:00:00.000000Z"}  # fmt: skip
    vals = {k: v for k, v in vals.items() if k in cols}
    for k, c in cols.items():  # any other NOT NULL column without default
        if c[3] and c[4] is None and k not in vals and not c[5]:
            vals[k] = ""
    w.h.db.conn.execute("PRAGMA foreign_keys=OFF")
    w.h.db.conn.execute(
        f"INSERT INTO mail_item ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", tuple(vals.values())
    )
    w.h.db.conn.commit()


async def test_refused_attachment_is_noted_on_the_matter_and_change_posts_a_file_card(tmp_path, env):
    w = World(tmp_path, env)
    matter = w.open("<claim@insurer>")
    bad = FI.hand_in(env.home, _file(tmp_path, "invoice.pdf", b"MZ" + b"\x00" * 50), channel="mail",
                     original_name="invoice.pdf", item="email:<claim@insurer>")  # fmt: skip
    FI.record_refused(env.home, bad, channel="mail", item="email:<claim@insurer>")
    _hand(w, tmp_path, "<claim@insurer>")
    await w.cycle()
    ev = w.m.events(matter, 10)
    assert any("invoice.pdf was not saved: the content is a program" in e["text"] for e in ev)
    text, _ = w.card(matter)
    assert "invoice.pdf: not saved" in text and "1. " in text and "2. " in text
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    fexit.propose(env.p, fid, {"category": "health", "title": "EOB", "confidence": 0.5}, by="model")
    await w.cycle()
    n = len(w.h.bot.sent())
    await w.h.gw.handle_update(w.press(f"mf:c:{fid}"))
    await w.h.gw.flush_outbox()
    card = w.h.bot.sent()[n]
    assert "EOB" in card["text"] and card.get("message_thread_id") == 501
    assert {f"fp:y:{fid}", f"fp:c:{fid}"} <= set(_btns(card["reply_markup"]))


def _btns(mk) -> list[str]:
    mk = json.loads(mk) if isinstance(mk, str) else mk
    if mk is not None and not isinstance(mk, dict):
        mk = mk.to_dict()
    return [b["callback_data"] for row in (mk or {}).get("inline_keyboard", []) for b in row]


def test_row_lines_never_carry_markdown_from_untrusted_names():
    r = {
        "name": "*EOB*[x](http://evil)`.pdf",
        "kind": "proposal",
        "proposed": {"category": "health"},
        "file_id": 3,
    }
    line = MF.row_line(r, None)
    assert "*" not in line and "[" not in line and "`" not in line
    assert MF.row_buttons(r, 2) == [
        {"text": "OK 2", "callback_data": "mf:y:3"},
        {"text": "Change 2", "callback_data": "mf:c:3"},
    ]
    assert MF.row_buttons({**r, "kind": "filed"}, None) == []
    assert os.path.basename(MF.__file__) == "matter_files.py"
