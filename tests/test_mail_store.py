"""W4 (backlog 8b): Mail store reader. Uses a fixture store built from tests/fixtures/mail_store;
never reads ~/Library/Mail (only the `live` test does, in the supervised setup session)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

from agent_harbor.connectors import _subproc, mail_store
from agent_harbor.connectors.mail_store import (
    FreshnessState,
    MailCursor,
    MailStoreConfigError,
    MailStoreFormatChanged,
    check_freshness,
    partial_action,
    save_attachments,
    scan,
)

SCHEMA = Path(__file__).parent / "fixtures" / "mail_store" / "schema.sql"
ACC = "1A2B3C4D-0000-4000-8000-00000000000A"  # allowlisted account id
OTHER = "9F9F9F9F-0000-4000-8000-00000000000B"  # e.g. the work account: never read
NOW = 1_800_000_000.0
DAY = 86400


class Store:
    """A fake ~/Library/Mail with a V10 Envelope Index and .emlx files."""

    def __init__(self, root: Path):
        self.root = root
        self.vdir = root / "V10"
        self.index = self.vdir / "MailData" / "Envelope Index"
        self.index.parent.mkdir(parents=True)
        con = sqlite3.connect(self.index)
        con.executescript(SCHEMA.read_text())
        con.commit()
        con.close()
        self.boxes = {}
        for acc, name in [(ACC, "INBOX"), (ACC, "Shelly"), (ACC, "[Gmail]/All Mail"), (OTHER, "INBOX")]:
            url = f"imap://{acc}/" + urllib.parse.quote(name, safe="/")  # %5BGmail%5D/All%20Mail
            self.boxes[(acc, name)] = self._exec("INSERT INTO mailboxes (url) VALUES (?)", url)

    def _exec(self, sql, *args):
        con = sqlite3.connect(self.index)
        try:
            cur = con.execute(sql, args)
            con.commit()
            return cur.lastrowid
        finally:
            con.close()

    def add(self, acc, box, msgid, *, received=NOW - 60, subject="Hello", body="Body text",
            emlx="full", attachment=None, rowid=None, labels=(), sender="a@example.com"):
        """`box` is where the row is stored (messages.mailbox); `labels` are Gmail label
        mailboxes of the same account linked through the labels table."""
        subj = self._exec("INSERT INTO subjects (subject) VALUES (?)", subject)
        self._exec("INSERT OR IGNORE INTO addresses (address, comment) VALUES (?, ?)", sender, "Ann")
        con = sqlite3.connect(self.index)
        addr = con.execute("SELECT ROWID FROM addresses WHERE address=?", (sender,)).fetchone()[0]
        con.close()
        glob = self._exec("INSERT INTO message_global_data (message_id_header) VALUES (?)", msgid)
        cols = "global_message_id, sender, subject, date_sent, date_received, mailbox"
        vals = [glob, addr, subj, int(received) - 5, int(received), self.boxes[(acc, box)]]
        if rowid is not None:
            cols, vals = "ROWID, " + cols, [rowid, *vals]
        rid = self._exec(
            f"INSERT INTO messages ({cols}) VALUES ({','.join('?' * len(vals))})", *vals
        )
        for lb in labels:
            self._exec("INSERT INTO labels (message_id, mailbox_id) VALUES (?, ?)", rid,
                       self.boxes[(acc, lb)])
        if emlx:
            self.write_emlx(acc, box, rid, msgid, subject, body, partial=(emlx == "partial"),
                            attachment=attachment)
        return rid

    def write_emlx(self, acc, box, rowid, msgid, subject, body, *, partial=False, attachment=None):
        mbox = self.vdir / acc
        for part in box.split("/"):
            mbox = mbox / f"{part}.mbox"
        n = rowid // 1000
        data = mbox / "5E6F7A8B-STORE" / "Data"
        msgs = data.joinpath(*reversed(str(n)), "Messages") if n else data / "Messages"
        msgs.mkdir(parents=True, exist_ok=True)
        if attachment:
            name, payload = attachment
            import base64

            raw = (
                f"Message-ID: {msgid}\r\nSubject: {subject}\r\nFrom: Ann <a@example.com>\r\n"
                "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
                f"--XX\r\nContent-Type: text/plain\r\n\r\n{body}\r\n"
                f"--XX\r\nContent-Type: application/pdf\r\n"
                f'Content-Disposition: attachment; filename="{name}"\r\n'
                "Content-Transfer-Encoding: base64\r\n\r\n"
                f"{base64.b64encode(payload).decode()}\r\n--XX--\r\n"
            ).encode()
        else:
            raw = (
                f"Message-ID: {msgid}\r\nSubject: {subject}\r\nFrom: Ann <a@example.com>\r\n"
                f"Content-Type: text/plain\r\n\r\n{body}\r\n"
            ).encode()
        plist = b'<?xml version="1.0"?><plist version="1.0"><dict></dict></plist>'
        suffix = ".partial.emlx" if partial else ".emlx"
        (msgs / f"{rowid}{suffix}").write_bytes(str(len(raw)).encode() + b"\n" + raw + plist)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "Mail")


OWNER = "a@example.com"  # the fixture's sender plays the owner (a verified hand-off) unless a test says


def _scan(store, cursor=None, seen=(), **kw):
    kw.setdefault("owner_addresses", [OWNER])
    return scan([ACC], cursor, seen, mail_root=store.root, now=NOW, **kw)


def test_reads_only_allowlisted_inbox_and_shelly_and_dedupes(store):
    store.add(ACC, "INBOX", "<a@x>", body="first body")
    a = store.add(ACC, "Shelly", "<a@x>", body="first body")  # same message also in Shelly
    store.add(ACC, "Shelly", "<b@x>")
    store.add(ACC, "[Gmail]/All Mail", "<c@x>")  # All Mail duplicates everything: never read
    store.add(OTHER, "INBOX", "<work@x>")  # not on the allowlist
    r = _scan(store)
    assert [m.message_id for m in r.messages] == ["<a@x>", "<b@x>"]
    first = r.messages[0]
    # one result per Message-ID; the Shelly copy (hand-off) wins over the INBOX copy
    assert first.rowid == a and first.account == ACC and first.mailbox == "Shelly"
    assert first.body_text.strip() == "first body"
    assert first.sender_address == "a@example.com" and first.subject == "Hello"
    assert r.rescanned is True and r.has_more is False  # first call = 7-day rescan
    assert r.cursor.last_rowid == 5 and r.cursor.since is None
    assert r.newest_received == int(NOW - 60)


GMAIL = "[Gmail]/All Mail"


def test_gmail_inbox_and_shelly_come_from_labels_once_with_all_mail_emlx(store):
    # Gmail: rows live under All Mail; INBOX/Shelly membership is only in `labels`.
    store.add(ACC, GMAIL, "<archived@x>")  # in All Mail, no allowed label: never read
    i = store.add(ACC, GMAIL, "<in@x>", labels=["INBOX"], body="gmail inbox body")
    b = store.add(ACC, GMAIL, "<both@x>", labels=["INBOX", "Shelly"])
    store.add(OTHER, "INBOX", "<work@x>")
    r = _scan(store)
    assert [(m.message_id, m.mailbox, m.account) for m in r.messages] == [
        ("<in@x>", "INBOX", ACC),
        ("<both@x>", "Shelly", ACC),  # one result; the hand-off label wins
    ]
    first = r.messages[0]
    assert first.rowid == i and first.body_text.strip() == "gmail inbox body"
    assert "/[Gmail].mbox/All Mail.mbox/" in first.emlx_path and not first.missing_body
    assert r.messages[1].rowid == b and r.cursor.last_rowid == 4


def test_gmail_shelly_label_alone_and_cursor_follows_labels(store):
    r1 = _scan(store)
    s = store.add(ACC, GMAIL, "<handoff@x>", labels=["Shelly"])
    store.add(ACC, GMAIL, "<archived@x>")
    r2 = _scan(store, r1.cursor)
    assert [(m.rowid, m.mailbox) for m in r2.messages] == [(s, "Shelly")]
    seen = {k for m in r2.messages for k in mail_store.seen_keys(m)}
    assert seen == {"<handoff@x>", "shelly:<handoff@x>"}
    assert _scan(store, r2.cursor, seen).messages == []


def test_icloud_direct_and_gmail_labels_mixed(store):
    d = store.add(ACC, "INBOX", "<direct@x>")  # iCloud-style: stored in INBOX itself
    g = store.add(ACC, GMAIL, "<label@x>", labels=["INBOX"])
    s = store.add(ACC, GMAIL, "<label@x>", labels=["Shelly"])  # same Message-ID twice: deduped
    r = _scan(store)
    assert g < s  # the INBOX copy is dropped in favour of the hand-off
    assert [(m.rowid, m.message_id, m.mailbox) for m in r.messages] == [
        (d, "<direct@x>", "INBOX"), (s, "<label@x>", "Shelly")
    ]
    assert "/INBOX.mbox/" in r.messages[0].emlx_path


def _seen(*results):
    return {k for r in results for m in r.messages for k in mail_store.seen_keys(m)}


def _label(store, rid, box="Shelly"):
    store._exec("INSERT INTO labels (message_id, mailbox_id) VALUES (?, ?)", rid,
                store.boxes[(ACC, box)])


def test_shelly_label_on_older_message_is_one_handoff(store):
    old = store.add(ACC, GMAIL, "<old@x>", labels=["INBOX"], received=NOW - 10 * DAY)
    store.add(ACC, GMAIL, "<new@x>", labels=["INBOX"], received=NOW - DAY)
    r1 = _scan(store)  # first call: 7-day rescan; <old@x> is outside it
    assert [m.message_id for m in r1.messages] == ["<new@x>"]
    seen = _seen(r1) | {"<old@x>"}  # handled long ago as plain INBOX mail
    assert _scan(store, r1.cursor, seen).messages == []
    _label(store, old)  # the owner applies Shelly in Gmail: a labels row, no new message row
    r2 = _scan(store, r1.cursor, seen)
    (h,) = r2.messages
    assert (h.rowid, h.mailbox, h.recheck, h.message_id) == (old, "Shelly", True, "<old@x>")
    assert "/[Gmail].mbox/All Mail.mbox/" in h.emlx_path and h.body_text.strip() == "Body text"
    assert r2.cursor.last_rowid == r1.cursor.last_rowid  # the re-check never moves the cursor
    seen |= _seen(r2)
    assert _scan(store, r2.cursor, seen).messages == []  # exactly once
    # an INBOX message seen this week, then labelled Shelly: reported once more, as a hand-off
    new = store.add(ACC, GMAIL, "<later@x>", labels=["INBOX"])
    r3 = _scan(store, r2.cursor, seen)
    assert [(m.message_id, m.mailbox) for m in r3.messages] == [("<later@x>", "INBOX")]
    seen |= _seen(r3)
    _label(store, new)
    r4 = _scan(store, r3.cursor, seen)
    assert [(m.message_id, m.mailbox, m.recheck) for m in r4.messages] == [("<later@x>", "Shelly", True)]
    assert _scan(store, r4.cursor, seen | _seen(r4)).messages == []


def test_shelly_recheck_window_and_child_skips_seen_bodies(store, monkeypatch):
    store.add(ACC, GMAIL, "<ancient@x>", labels=["Shelly"], received=NOW - 31 * DAY)
    store.add(ACC, GMAIL, "<recent@x>", labels=["Shelly"], received=NOW - 20 * DAY)
    cur = _scan(store).cursor  # baseline window: neither is in the last 7 days
    r = _scan(store, cur)
    assert [m.message_id for m in r.messages] == ["<recent@x>"]  # 30-day window only
    # the child is told the seen hand-off keys and does not read their .emlx again
    reads = []
    real = mail_store._read_emlx
    monkeypatch.setattr(mail_store, "_read_emlx", lambda p: reads.append(p) or real(p))
    in_process = lambda mod, req, t: {"ok": True, "result": mail_store._scan(req)}  # noqa: E731
    monkeypatch.setattr(mail_store, "run_child", in_process)
    assert _scan(store, cur, _seen(r)).messages == [] and reads == []


def test_probe_does_not_hold_cursor_for_partial_recheck(store, tmp_path):
    from agent_harbor.engine import probe_mail as P

    old = store.add(ACC, GMAIL, "<old@x>", labels=["INBOX"], received=NOW - 10 * DAY, emlx="partial")
    cur = _scan(store).cursor
    _label(store, old)
    allow = tmp_path / "allow.json"
    allow.write_text('{"enabled": true, "accounts": ["%s"]}' % ACC)
    res = P.probe({"accounts": [ACC]}, cur, {"<old@x>"}, allowlist_path=allow,
                  state=P.ProbeState(tmp_path / "st.json"), mail_root=store.root, now=NOW,
                  launcher=lambda: None)
    assert res.messages == [] and res.held == 0 and res.cursor.last_rowid == cur.last_rowid


# ---- review fixes (tasks 0060/0061) ---------------------------------------------------------------


STRANGER = "promo@shop.example"


def test_shelly_label_from_a_stranger_is_plain_inbox_mail(store):
    """Finding 3: a message that arrives already labelled Shelly (e.g. a Gmail filter) from someone
    who is not the owner is normal INBOX mail; it never turns into a hand-off later."""
    cur = _scan(store).cursor
    store.add(ACC, GMAIL, "<promo@x>", labels=["INBOX", "Shelly"], sender=STRANGER)
    store.add(ACC, GMAIL, "<mine@x>", labels=["Shelly"], sender="Owner@Example.com")
    r = scan([ACC], cur, (), mail_root=store.root, now=NOW)  # default owner list
    by = {m.message_id: m for m in r.messages}
    assert by["<promo@x>"].mailbox == "INBOX" and by["<promo@x>"].shelly_unverified
    assert mail_store.seen_keys(by["<promo@x>"]) == ["shelly:<promo@x>", "<promo@x>"]
    assert by["<mine@x>"].mailbox == "Shelly"  # the owner's own address (case-insensitive)
    seen = _seen(r)
    # later scans: the 30-day Shelly re-check finds <promo@x> again, but it is never a hand-off
    assert scan([ACC], r.cursor, seen, mail_root=store.root, now=NOW).messages == []


def test_stranger_mail_seen_first_then_labelled_is_a_handoff(store):
    cur = _scan(store).cursor
    rid = store.add(ACC, GMAIL, "<bill@x>", labels=["INBOX"], sender=STRANGER)
    r1 = _scan(store, cur, owner_addresses=["owner@example.com"])
    assert [(m.message_id, m.mailbox) for m in r1.messages] == [("<bill@x>", "INBOX")]
    seen = _seen(r1)
    _label(store, rid)  # the owner labels it Shelly later
    r2 = _scan(store, r1.cursor, seen, owner_addresses=["owner@example.com"])
    assert [(m.message_id, m.mailbox, m.shelly_unverified) for m in r2.messages] == [
        ("<bill@x>", "Shelly", False)
    ]


def test_probe_filters_unverified_shelly_mail_and_reads_owner_list(store, tmp_path):
    from agent_harbor.engine import probe_mail as P

    cur = _scan(store).cursor
    store.add(ACC, GMAIL, "<promo@x>", labels=["Shelly"], sender=STRANGER)
    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps({"enabled": True, "accounts": [ACC], "owner_addresses": ["me@home.example"]}))
    assert P.read_owner_addresses(allow) == ["me@home.example"]
    res = P.probe({"accounts": [ACC], "ignore_senders": [STRANGER]}, cur, {}, allowlist_path=allow,
                  state=P.ProbeState(tmp_path / "st.json"), mail_root=store.root, now=NOW,
                  launcher=lambda: None)
    (p,) = res.messages
    assert (p.m.mailbox, p.state, p.reason) == ("INBOX", "filtered", "ignored sender")
    # missing or empty list: the defaults, never "nobody"
    allow.write_text(json.dumps({"enabled": True, "accounts": [ACC], "owner_addresses": []}))
    assert P.read_owner_addresses(allow) == list(mail_store.OWNER_ADDRESSES)


def test_shelly_mailbox_name_is_case_insensitive_everywhere():
    """Finding 6: the probe filter and the attachment rule compare like mail_store does."""
    from agent_harbor.engine import probe_mail as P
    from agent_harbor.worker import engine_email as W

    m = mail_store.MailMessage(1, ACC, "shelly", "<x@x>", "s", "noreply@x.example", "", 0, 0, None)
    assert P.filter_reason(m, {"ignore_senders": ["noreply@x.example"]}) is None
    assert mail_store.seen_key(m) == "shelly:<x@x>"
    assert W._wants_attachments("act", None, "SHELLY") is True


def test_inbox_label_written_after_the_probe_is_found_by_the_lookback(store, monkeypatch):
    """Finding 4: Gmail writes the row first and its INBOX label a moment later; a probe in
    between moves the cursor past the row. The 2 h lookback finds it, once."""
    cur = _scan(store).cursor
    rid = store.add(ACC, GMAIL, "<late@x>", received=NOW - 300)  # no label yet
    old = store.add(ACC, GMAIL, "<old@x>", received=NOW - 3 * 3600)
    r1 = _scan(store, cur)
    assert r1.messages == [] and r1.cursor.last_rowid >= old
    _label(store, rid, "INBOX")
    _label(store, old, "INBOX")  # outside the 2 h window: not noticed
    r2 = _scan(store, r1.cursor)
    assert [(m.message_id, m.mailbox, m.recheck) for m in r2.messages] == [("<late@x>", "INBOX", True)]
    assert r2.cursor.last_rowid == r1.cursor.last_rowid
    # the child skips it once seen, before reading the body
    reads = []
    real = mail_store._read_emlx
    monkeypatch.setattr(mail_store, "_read_emlx", lambda p: reads.append(p) or real(p))
    in_process = lambda mod, req, t: {"ok": True, "result": mail_store._scan(req)}  # noqa: E731
    monkeypatch.setattr(mail_store, "run_child", in_process)
    assert _scan(store, r2.cursor, ["<late@x>"]).messages == [] and reads == []


def test_seen_keys_sent_to_the_child_are_the_newest(store, monkeypatch):
    """Finding 7: the lease lists seen keys newest first; the cap keeps those, not the
    alphabetically last ones."""
    sent = {}

    def fake_call(req, timeout):
        sent.update(req)
        return {"messages": [], "cursor": None, "rescanned": False, "has_more": False,
                "newest_received": None}

    monkeypatch.setattr(mail_store, "_call", fake_call)
    monkeypatch.setattr(mail_store, "SEEN_SHELLY_MAX", 2)
    monkeypatch.setattr(mail_store, "SEEN_RECENT_MAX", 2)
    seen = dict.fromkeys(["shelly:<a@x>", "<z@x>", "shelly:<b@x>", "<y@x>", "shelly:<z@x>", "<a@x>"])
    _scan(store, MailCursor(1, "x"), seen)
    assert sent["seen_shelly"] == ["shelly:<a@x>", "shelly:<b@x>"]
    assert sent["seen_recent"] == ["<z@x>", "<y@x>"]


def test_label_rescan_keeps_date_bound_and_seen(store):
    store.add(ACC, GMAIL, "<old@x>", labels=["INBOX"], received=NOW - 8 * DAY)
    store.add(ACC, GMAIL, "<seen@x>", labels=["INBOX"], received=NOW - DAY)
    store.add(ACC, GMAIL, "<new@x>", labels=["INBOX"], received=NOW - 60)
    r = _scan(store, seen={"<seen@x>"})
    assert r.rescanned and [m.message_id for m in r.messages] == ["<new@x>"]


def test_store_without_labels_table_still_reads_direct_mailboxes(store):
    store.add(ACC, "INBOX", "<a@x>")
    con = sqlite3.connect(store.index)
    con.execute("DROP TABLE labels")
    con.execute("DELETE FROM mailboxes WHERE url LIKE '%Gmail%'")  # an iCloud-only store
    con.commit()
    con.close()
    assert [m.message_id for m in _scan(store).messages] == ["<a@x>"]


def test_gmail_account_without_labels_table_fails_closed(store):
    """Review fix: an allowlisted account with [Gmail] mailboxes keeps INBOX membership only in
    `labels`; without the table the reader would silently see nothing. It fails closed instead."""
    store.add(ACC, "INBOX", "<a@x>")
    con = sqlite3.connect(store.index)
    con.execute("DROP TABLE labels")
    con.commit()
    con.close()
    with pytest.raises(MailStoreFormatChanged, match="no labels table"):
        _scan(store)
    # a Gmail account that is NOT on the allowlist does not matter
    assert scan([OTHER], None, (), mail_root=store.root, now=NOW).messages == []


def test_labels_table_with_other_columns_fails_closed(store):
    con = sqlite3.connect(store.index)
    con.executescript("DROP TABLE labels; CREATE TABLE labels (msg INTEGER, box INTEGER);")
    con.close()
    with pytest.raises(MailStoreFormatChanged, match="labels lacks mailbox_id, message_id"):
        _scan(store)


def test_empty_allowlist_is_refused(store):
    with pytest.raises(MailStoreConfigError):
        scan([], None, mail_root=store.root)
    with pytest.raises(MailStoreConfigError):
        scan(["  "], None, mail_root=store.root)


def test_store_opened_read_only_and_left_untouched(store):
    store.add(ACC, "INBOX", "<a@x>")
    before = hashlib.sha256(store.index.read_bytes()).hexdigest()
    os.chmod(store.index, 0o444)
    os.chmod(store.index.parent, 0o555)  # no journal could be created either
    try:
        assert len(_scan(store).messages) == 1
    finally:
        os.chmod(store.index.parent, 0o755)
        os.chmod(store.index, 0o644)
    assert hashlib.sha256(store.index.read_bytes()).hexdigest() == before


def test_runs_in_subprocess_with_20s_timeout(store, monkeypatch):
    calls = []
    real = _subproc.run_child

    def spy(module, request, timeout):
        calls.append((module, request["op"], timeout))
        return real(module, request, timeout)

    monkeypatch.setattr(mail_store, "run_child", spy)
    _scan(store)
    assert calls == [("agent_harbor.connectors.mail_store", "scan", 20.0)]


@pytest.mark.parametrize(
    "ddl, problem",
    [
        (
            "ALTER TABLE message_global_data RENAME COLUMN message_id_header TO msgid_hdr",
            "message_global_data lacks message_id_header",
        ),
        ("DROP TABLE subjects", "table subjects missing"),
        ("ALTER TABLE messages RENAME COLUMN date_received TO received_at", "messages lacks date_received"),
    ],
)
def test_schema_change_fails_closed(store, ddl, problem):
    store.add(ACC, "INBOX", "<a@x>")
    con = sqlite3.connect(store.index)
    con.execute(ddl)
    con.commit()
    con.close()
    with pytest.raises(MailStoreFormatChanged) as e:
        _scan(store)
    assert str(e.value).startswith("Mail store format changed")
    assert problem in str(e.value)


def test_new_store_version_folder_fails_closed(tmp_path):
    (tmp_path / "Mail" / "V11" / "MailData").mkdir(parents=True)
    with pytest.raises(MailStoreFormatChanged, match="Mail store format changed: expected V10, found V11"):
        scan([ACC], None, mail_root=tmp_path / "Mail")


def test_missing_store_is_unavailable(tmp_path):
    with pytest.raises(mail_store.MailStoreUnavailable):
        scan([ACC], None, mail_root=tmp_path / "nothing")


def test_cursor_returns_only_new_messages(store):
    store.add(ACC, "INBOX", "<a@x>")
    r1 = _scan(store)
    store.add(OTHER, "INBOX", "<work@x>")
    new = store.add(ACC, "INBOX", "<n@x>")
    r2 = _scan(store, r1.cursor)
    assert r2.rescanned is False
    assert [m.rowid for m in r2.messages] == [new]
    r3 = _scan(store, r2.cursor)
    assert r3.messages == [] and r3.cursor.last_rowid == new


def test_cursor_above_max_rowid_rescans_7_days_deduped(store):
    store.add(ACC, "INBOX", "<old@x>", received=NOW - 8 * DAY)
    store.add(ACC, "INBOX", "<seen@x>", received=NOW - 2 * DAY)
    store.add(ACC, "INBOX", "<new@x>", received=NOW - 3600)
    file_id = _scan(store).cursor.file_id
    r = _scan(store, MailCursor(last_rowid=999, file_id=file_id), seen={"<seen@x>"})
    assert r.rescanned is True
    assert [m.message_id for m in r.messages] == ["<new@x>"]  # old: outside 7 days; seen: deduped


def test_changed_file_id_rescans(store):
    store.add(ACC, "INBOX", "<a@x>", received=NOW - DAY)
    r1 = _scan(store)
    # Mail rebuilt its index: a new file (new inode) with new row ids.
    copy = store.index.with_name("rebuilt")
    copy.write_bytes(store.index.read_bytes())
    os.replace(copy, store.index)
    r2 = _scan(store, r1.cursor, seen=set())
    assert r2.rescanned is True and [m.message_id for m in r2.messages] == ["<a@x>"]
    r3 = _scan(store, r1.cursor, seen={"<a@x>"})
    assert r3.messages == []


def test_rescan_continues_over_batches_keeping_the_date_bound(store):
    for i in range(3):
        store.add(ACC, "INBOX", f"<r{i}@x>", received=NOW - DAY)
    store.add(ACC, "INBOX", "<ancient@x>", received=NOW - 30 * DAY)  # higher row id, old date
    r1 = _scan(store, batch=2)
    assert r1.has_more and r1.cursor.since == int(NOW - 7 * DAY)
    r2 = _scan(store, r1.cursor, batch=2)
    assert [m.message_id for m in r2.messages] == ["<r2@x>"]
    assert not r2.has_more and r2.cursor.since is None and r2.cursor.last_rowid == 4


def test_partial_and_missing_emlx(store):
    store.add(ACC, "INBOX", "<p@x>", emlx="partial", body="headers only")
    store.add(ACC, "INBOX", "<m@x>", emlx=None)
    store.add(ACC, "INBOX", "<f@x>")
    p, m, f = _scan(store).messages
    assert p.partial and not p.missing_body and p.emlx_path.endswith(".partial.emlx")
    assert m.missing_body and m.emlx_path is None and m.message_id == "<m@x>"
    assert not f.partial and not f.missing_body
    assert partial_action(first_seen=NOW - 600, now=NOW) == "retry"
    assert partial_action(first_seen=NOW - 3601, now=NOW) == "fallback"


def test_corrupt_emlx_is_treated_as_missing_body(store):
    store.add(ACC, "INBOX", "<bad@x>")
    (path,) = store.vdir.rglob("*.emlx")
    path.write_bytes(b"not-a-length\ngarbage")
    (msg,) = _scan(store).messages
    assert msg.missing_body and msg.message_id == "<bad@x>" and msg.body_text is None


def test_emlx_path_for_large_row_ids(store):
    rid = store.add(ACC, "Shelly", "<big@x>", rowid=123456, body="deep")
    (msg,) = _scan(store).messages
    assert msg.rowid == rid == 123456
    assert "/Data/3/2/1/Messages/123456.emlx" in msg.emlx_path
    assert msg.body_text.strip() == "deep"


def test_attachments_listed_and_saved_safely(store, tmp_path):
    store.add(ACC, "INBOX", "<att@x>", attachment=("../../evil.pdf", b"%PDF-1.4 data"))
    (msg,) = _scan(store).messages
    assert msg.attachments == [
        {"name": "../../evil.pdf", "content_type": "application/pdf", "size": 13}
    ]
    dest = tmp_path / "spool"
    dest.mkdir()
    (saved,) = save_attachments(msg.emlx_path, dest, mail_root=store.root)
    assert Path(saved["path"]).parent == dest and Path(saved["path"]).read_bytes() == b"%PDF-1.4 data"
    outside = tmp_path / "x.emlx"
    outside.write_bytes(Path(msg.emlx_path).read_bytes())
    with pytest.raises(MailStoreConfigError):
        save_attachments(str(outside), dest, mail_root=store.root)


def test_hung_child_times_out_and_frees_its_slot(store, tmp_path, monkeypatch):
    hang = tmp_path / "hang.sh"
    hang.write_text("#!/bin/sh\nexec sleep 30\n")
    hang.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(hang))
    t0 = time.monotonic()
    with pytest.raises(_subproc.ConnectorTimeout):
        scan([ACC], None, mail_root=store.root, timeout=0.5)
    assert time.monotonic() - t0 < 5
    deadline = time.monotonic() + 5
    while _subproc.inflight() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _subproc.inflight() == 0


def test_freshness_starts_mail_once_then_incident():
    launches = []
    st = FreshnessState()
    noon = time.mktime((2027, 1, 13, 12, 0, 0, 0, 0, -1))
    stale = noon - 3 * 3600
    kw = {"launcher": lambda: launches.append(1)}
    assert check_freshness(noon - 600, st, now=noon, **kw) == "fresh"
    assert check_freshness(stale, st, now=noon, **kw) == "launched"
    assert check_freshness(stale, st, now=noon + 600, **kw) == "waiting"
    assert check_freshness(stale, st, now=noon + 1801, **kw) == "incident"
    assert check_freshness(stale, st, now=noon + 7200, **kw) == "incident"
    assert launches == [1]  # started once only
    assert check_freshness(noon + 7100, st, now=noon + 7200, **kw) == "fresh"
    assert st.launched_at is None
    night = time.mktime((2027, 1, 13, 3, 0, 0, 0, 0, -1))
    assert check_freshness(night - 5 * 3600, FreshnessState(), now=night, **kw) == "night"
    assert launches == [1]


@pytest.mark.live
def test_live_real_store_schema_matches():
    """Run only in the supervised setup session (PERSONAL_AGENT 6.7 step 8), from a worker task
    (the worker's Python has Full Disk Access; plain ssh does not). Never at night."""
    vdir, index = mail_store._store_paths(mail_store.DEFAULT_MAIL_ROOT)
    con = mail_store._connect(index)
    try:
        mail_store.check_schema(con)
    finally:
        con.close()
