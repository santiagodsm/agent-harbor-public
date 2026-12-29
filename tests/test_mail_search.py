"""Task 0105 L1: Mail store search beyond 7 days (connectors/mail_store.search), the
`harbor-mail recent --days N --query X` path and the A10 tracker's long mail window. Fixture
stores only (tests/test_mail_store.Store); never ~/Library/Mail."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_mail_store import ACC, DAY, NOW, OTHER, Store

from agent_harbor.awareness import tracker_sources as AS
from agent_harbor.awareness import trackers as TR
from agent_harbor.connectors import _subproc
from agent_harbor.connectors import mail_store as MS
from agent_harbor.engine import tool_cli
from agent_harbor.worker import engine_tracker as ET
from agent_harbor.worker import tracker_sources as WS

PERSON, SCOPE = "owner", "personal:owner"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "Mail")
    for acc, name in [(ACC, "Archive"), (ACC, "Trash"), (ACC, "[Gmail]/Spam")]:
        s.boxes[(acc, name)] = s._exec("INSERT INTO mailboxes (url) VALUES (?)", f"imap://{acc}/{name}")
    return s


def _search(store, **kw):
    kw.setdefault("since", NOW - 400 * DAY)
    kw.setdefault("now", NOW)
    return MS.search(PERSON, SCOPE, [ACC], mail_root=store.root, **kw)


def test_date_range_and_filters_over_old_mail(store):
    store.add(
        ACC, "INBOX", "<new@x>", received=NOW - 2 * DAY, subject="Flight reminder", sender="no@united.com"
    )
    store.add(
        ACC,
        "INBOX",
        "<old@x>",
        received=NOW - 90 * DAY,
        subject="Reservación confirmada",
        sender="hola@mail.aeromexico.com",
    )
    store.add(
        ACC, "INBOX", "<older@x>", received=NOW - 300 * DAY, subject="Your receipt", sender="bill@netflix.com"
    )
    store.add(
        ACC,
        "INBOX",
        "<ancient@x>",
        received=NOW - 420 * DAY,
        subject="Your receipt",
        sender="bill@netflix.com",
    )
    store.add(
        OTHER, "INBOX", "<work@x>", received=NOW - 90 * DAY, subject="Your receipt", sender="bill@netflix.com"
    )
    # domain (subdomains too), accents ignored in subject words
    assert [m.message_id for m in _search(store, senders=["@aeromexico.com"]).messages] == ["<old@x>"]
    assert [m.message_id for m in _search(store, subject_words=["reservacion"]).messages] == ["<old@x>"]
    # exact address; the 420-day message and the non-allowlisted account are never read
    r = _search(store, senders=["bill@netflix.com"])
    assert [m.message_id for m in r.messages] == ["<older@x>"] and not r.has_more and r.cursor is None
    # date range: since/until bound the window
    r = _search(store, query="receipt", since=NOW - 400 * DAY, until=NOW - 200 * DAY)
    assert [m.message_id for m in r.messages] == ["<older@x>"]
    assert _search(store, query="receipt", since=NOW - 100 * DAY).messages == []
    # match any vs all; headers only (no body read)
    r = _search(store, senders=["@united.com"], subject_words=["receipt"])
    assert {m.message_id for m in r.messages} == {"<new@x>", "<older@x>"}
    r = _search(store, senders=["@netflix.com"], subject_words=["flight"], match="all")
    assert r.messages == []
    m = _search(store, query="united").messages[0]
    assert m.body_text is None and m.emlx_path is None and not m.missing_body
    assert _search(store, query="united", with_body=True, limit=5).messages[0].body_text.startswith("Body")


def test_bounds_scope_and_refusals(store):
    with pytest.raises(ValueError):  # past 400 days
        _search(store, query="x", since=NOW - 401 * DAY)
    with pytest.raises(ValueError):  # older than 7 days needs a filter
        _search(store, since=NOW - 30 * DAY)
    assert _search(store, since=NOW - 3 * DAY).messages == []  # 7 days or less: allowed
    for bad in (
        {"limit": 0},
        {"limit": 501},
        {"limit": 51, "with_body": True},
        {"match": "some"},
        {"order": "random"},
        {"cursor": -1},
        {"until": NOW - 401 * DAY + 5},
    ):
        with pytest.raises(ValueError):
            _search(store, query="x", **bad)
    for person, scope in (("owner", "family:rivera"), ("robin", "personal:robin"), (None, SCOPE)):
        with pytest.raises(MS.MailStoreConfigError, match="refused"):
            MS.search(person, scope, [ACC], since=NOW - DAY, mail_root=store.root, now=NOW)
    with pytest.raises(MS.MailStoreConfigError):
        MS.search(PERSON, SCOPE, [], since=NOW - DAY, mail_root=store.root, now=NOW)


def test_archive_only_when_asked_and_never_trash_or_spam(store):
    store.add(ACC, "Archive", "<arch@x>", received=NOW - 60 * DAY, subject="Invoice 1")
    store.add(ACC, "Trash", "<trash@x>", received=NOW - 60 * DAY, subject="Invoice 2")
    store.add(
        ACC,
        "[Gmail]/All Mail",
        "<spam@x>",
        received=NOW - 60 * DAY,
        subject="Invoice 3",
        labels=("[Gmail]/Spam",),
    )
    store.add(
        ACC, "[Gmail]/All Mail", "<gin@x>", received=NOW - 60 * DAY, subject="Invoice 4", labels=("INBOX",)
    )
    assert [m.message_id for m in _search(store, query="invoice").messages] == ["<gin@x>"]
    r = _search(store, query="invoice", include_archive=True)
    assert {m.message_id: m.mailbox for m in r.messages} == {"<gin@x>": "INBOX", "<arch@x>": "Archive"}


def test_result_cap_and_cursor_pages(store):
    for i in range(12):
        store.add(ACC, "INBOX", f"<r{i}@x>", received=NOW - (20 + i) * DAY, subject=f"Receipt {i}")
    store.add(ACC, "INBOX", "<noise@x>", received=NOW - 25 * DAY, subject="Newsletter")
    seen, cursor, pages = [], None, 0
    while True:
        r = _search(store, query="receipt", limit=5, cursor=cursor)
        assert len(r.messages) <= 5
        seen += [m.message_id for m in r.messages]
        pages += 1
        if not r.has_more:
            break
        cursor = r.cursor
    assert pages == 3 and seen == [f"<r{i}@x>" for i in reversed(range(12))]  # newest row first
    r = _search(store, query="receipt", limit=5, order="oldest")
    assert [m.message_id for m in r.messages] == [f"<r{i}@x>" for i in range(5)] and r.has_more


def test_time_budget_returns_a_partial_page_and_hard_timeout(store, tmp_path, monkeypatch):
    for i in range(3):
        store.add(ACC, "INBOX", f"<t{i}@x>", received=NOW - 30 * DAY, subject="Receipt")
    req = {
        "mail_root": str(store.root),
        "accounts": [ACC],
        "since": int(NOW - 400 * DAY),
        "until": int(NOW + DAY),
        "senders": [],
        "subject_words": [],
        "query": "receipt",
        "match": "any",
        "limit": 10,
        "cursor": 77,
        "order": "newest",
        "include_archive": False,
        "with_body": False,
        "budget_s": 0,
    }
    out = MS._search(req)  # in-process: the child's own stop before the hard kill
    assert out["timed_out"] and out["has_more"] and out["messages"] == [] and out["cursor"] == 77
    # the parent's hard timeout still holds for a hung child
    hang = tmp_path / "hang.sh"
    hang.write_text("#!/bin/sh\nexec sleep 30\n")
    hang.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(hang))
    t0 = time.monotonic()
    with pytest.raises(_subproc.ConnectorTimeout):
        _search(store, query="receipt", timeout=0.5)
    assert time.monotonic() - t0 < 5


# ---- harbor-mail recent --days N --query X ------------------------------------------------------------


@pytest.fixture
def cli(store, tmp_path, monkeypatch):
    allow = tmp_path / "mail-allowlist.json"
    allow.write_text(json.dumps({"enabled": True, "accounts": [ACC]}))
    monkeypatch.setenv("HARBOR_MAIL_ALLOWLIST", str(allow))
    monkeypatch.setenv("HARBOR_MAIL_ROOT", str(store.root))
    monkeypatch.delenv("HARBOR_PERSON", raising=False)
    monkeypatch.delenv("HARBOR_SCOPE", raising=False)
    now = time.time()
    store.add(ACC, "INBOX", "<cli-old@x>", received=now - 200 * DAY, subject="Hotel reservation")
    store.add(ACC, "INBOX", "<cli-new@x>", received=now - DAY, subject="Hotel reservation")

    def run(*args):
        code = tool_cli.main(["mail", "recent", *args])
        return code

    return run


def test_recent_days_400_with_query_allowed_without_refused(cli, capsys, monkeypatch):
    assert cli("--days", "400", "--query", "hotel") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["untrusted"]
    assert [m["message_id"] for m in out["messages"]] == ["<cli-new@x>", "<cli-old@x>"]
    assert cli("--days", "400") == 4
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "refused" and "--query" in out["message"]
    assert cli("--days", "8", "--query", "   ") == 4
    capsys.readouterr()
    assert cli("--days", "401", "--query", "hotel") == 2  # usage
    assert "1-400" in capsys.readouterr().err
    # 7 days or less: the scan path, unchanged (the old message is outside it)
    assert cli("--days", "7", "--query", "hotel") == 0
    assert [m["message_id"] for m in json.loads(capsys.readouterr().out)["messages"]] == ["<cli-new@x>"]
    # another person's scope is refused by the search itself
    monkeypatch.setenv("HARBOR_SCOPE", "family:rivera")
    assert cli("--days", "30", "--query", "hotel") == 4
    assert json.loads(capsys.readouterr().out)["error"] == "refused"


# ---- A10 tracker: a 60-day mail window -------------------------------------------------------------


def test_tracker_window_days_cleaned():
    assert AS.clean_mail({"senders": ["@x.com"]}) == {
        "senders": ["@x.com"],
        "subject_has": [],
        "max_results": 100,
    }
    assert AS.clean_mail({"senders": ["@x.com"], "window_days": 7}) == AS.clean_mail({"senders": ["@x.com"]})
    assert AS.clean_mail({"senders": ["@x.com"], "window_days": 60})["window_days"] == 60
    for bad in (0, 401, "60", True):
        with pytest.raises(ValueError):
            AS.clean_mail({"senders": ["@x.com"], "window_days": bad})
    assert (
        TR.clean_sources({"mail": {"subject_has": ["remodel"], "window_days": 60}})[0]["mail"]["window_days"]
        == 60
    )


def test_tracker_60_day_window_returns_older_results(store, tmp_path, monkeypatch):
    allow = tmp_path / "mail-allowlist.json"
    allow.write_text(json.dumps({"enabled": True, "accounts": [ACC]}))
    monkeypatch.setattr(ET, "_now", lambda: datetime.fromtimestamp(NOW, UTC))
    store.add(
        ACC, "INBOX", "<q1@x>", received=NOW - 2 * DAY, subject="Remodel quote v2", sender="b@builder.com"
    )
    store.add(
        ACC, "INBOX", "<q0@x>", received=NOW - 45 * DAY, subject="Remodel quote", sender="b@builder.com"
    )
    store.add(
        ACC,
        "INBOX",
        "<q-1@x>",
        received=NOW - 90 * DAY,
        subject="Remodel first visit",
        sender="b@builder.com",
    )
    eng = {"person": PERSON, "scope": SCOPE, "source_data": {"mail": {"ok": True}}}
    s = SimpleNamespace(mail_root=store.root, allowlist=allow)
    cfg = {"senders": ["@builder.com"], "subject_has": [], "max_results": 100}
    short = WS.read_mail(eng, cfg, s, lambda: True)
    assert [c["external_id"] for c in short.candidates] == ["<q1@x>"]
    long = WS.read_mail(eng, {**cfg, "window_days": 60}, s, lambda: True)
    assert [c["external_id"] for c in long.candidates] == ["<q1@x>", "<q0@x>"]
    assert long.complete and long.start == datetime.fromtimestamp(NOW - 60 * DAY, UTC)
    assert all(c["data"]["trust"] == "T3" for c in long.candidates)
    capped = WS.read_mail(eng, {**cfg, "window_days": 100, "max_results": 1}, s, lambda: True)
    assert len(capped.candidates) == 1 and not capped.complete
    # another scope never reads his mail (lease check first, the search refuses as well)
    with pytest.raises(ET.SourceSkipped):
        WS.read_mail({**eng, "scope": "family:rivera"}, {**cfg, "window_days": 60}, s, lambda: True)


def test_manifest_and_help_say_days_1_400_over_7_needs_query():
    """Integration 0117 (fix g, L1 note): the catalog text and the wrapper's help match the CLI."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "tools" / "mail"
    want = "recent [--days 1-400] (over 7 needs --query)"
    desc = json.loads((root / "manifest.json").read_text())["description"]
    assert want in desc and "--days 1-7]" not in desc
    head = (root / "bin" / "harbor-mail").read_text()
    assert want in head and "--days 1-7]" not in head
