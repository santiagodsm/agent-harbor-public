"""Task 0103 X1: mail actions (handoff 2026-10-29 section 5 item 2, section 18 "0103 X1").

Fixture Mail store only (tests/test_mail_store.Store); the one-click client talks to a local HTTPS
test server on 127.0.0.1 with a throwaway self-signed certificate. No real network, no real
helper, no Contacts store."""

from __future__ import annotations

import json
import shutil
import ssl
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from phase1_helpers import AUTH, Harness
from test_mail_store import ACC, DAY, NOW, Store

from agent_harbor import mail_actions as MA
from agent_harbor.awareness import switches as SW
from agent_harbor.awareness._contract import Result
from agent_harbor.connectors import mail_headers as MH
from agent_harbor.connectors import mail_store as MS
from agent_harbor.engine import act
from agent_harbor.engine import email_path as EP
from agent_harbor.engine import probe_mail as P
from agent_harbor.engine.store import EngineStore, JobSpec
from agent_harbor.worker import mail_actions_worker as MW

SCOPE = "personal:owner"
P_ = "owner"


@pytest.fixture(autouse=True)
def _switches(tmp_path, monkeypatch):
    p = tmp_path / "awareness.json"
    p.write_text("{}")
    SW.set_path(p)
    monkeypatch.setenv("HARBOR_ENGINE_CONNECTORS", str(tmp_path / "engine-connectors.json"))
    monkeypatch.delenv("HARBOR_ENGINE_URL", raising=False)
    monkeypatch.delenv("HARBOR_ENGINE_TICKET", raising=False)
    yield p
    SW._DEFAULT = None


# ---- fixtures: messages ----------------------------------------------------------------------------


def ar(serv: str, body: str) -> str:
    return f"Authentication-Results: {serv};\r\n       {body}\r\n"


def raw_message(
    msgid: str,
    *,
    sender="Concertly <updates@concertly.com>",
    auth: str | None = None,
    dkim_d="concertly.com",
    signed="From:To:Subject:Date:List-Unsubscribe:List-Unsubscribe-Post",
    lu: str | None = "<https://127.0.0.1:{port}/u/abc?t=SECRET>, <mailto:unsub@concertly.com?subject=stop>",
    one_click=True,
    html: str | None = None,
    extra_top="",
) -> str:
    if auth is None:
        auth = ar(
            "mx.google.com",
            "dkim=pass header.i=@concertly.com header.s=s1 header.b=AbCdEf12;\r\n"
            "       spf=pass (google.com: domain of bounce@em.concertly.com designates 1.2.3.4 as\r\n"
            "        permitted sender) smtp.mailfrom=bounce@em.concertly.com;\r\n"
            "       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=concertly.com",
        )
    hdr = extra_top + "Delivered-To: owner@example.com\r\nReceived: by 2002:a05 with SMTP id x; Thu\r\n"
    hdr += auth
    hdr += f"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d={dkim_d}; s=s1;\r\n"
    hdr += f"\th={signed};\r\n\tb=AbCdEf12XYZ\r\n"
    hdr += f"From: {sender}\r\nTo: owner@example.com\r\nSubject: New shows near you\r\n"
    hdr += f"Message-ID: <{msgid}>\r\nDate: Thu, 29 Oct 2026 10:00:00 +0000\r\n"
    if lu is not None:
        hdr += f"List-Unsubscribe: {lu}\r\n"
    if one_click:
        hdr += "List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
    if html is not None:
        hdr += "MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html + "\r\n"
    else:
        hdr += "Content-Type: text/plain\r\n\r\nSee the new shows.\r\n"
    return hdr


class MailFix(Store):
    def put(self, msgid: str, raw: str, *, sender: str, received=NOW - 60, box="[Gmail]/All Mail"):
        rid = self.add(ACC, box, msgid, received=received, emlx=None, sender=sender, labels=("INBOX",))
        mbox = self.vdir / ACC
        for part in box.split("/"):
            mbox = mbox / f"{part}.mbox"
        msgs = mbox / "5E6F7A8B-STORE" / "Data" / "Messages"
        msgs.mkdir(parents=True, exist_ok=True)
        data = raw.encode()
        (msgs / f"{rid}.emlx").write_bytes(str(len(data)).encode() + b"\n" + data + b"<plist/>")
        return rid


# ---- fixtures: helper, server, ports -----------------------------------------------------------------


def fake_helper(directory: Path, version="1.5.0", code=0) -> Path:
    """A harbor-mac stand-in: the version in an Info.plist string (read, never run, by the version
    check), every call logged with its argv and stdin."""
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / "harbor-mac"
    p.write_text(
        "#!/bin/sh\n"
        f"# <key>CFBundleShortVersionString</key><string>{version}</string>\n"
        f'in=$(cat); printf \'%s\\t%s\\n\' "$*" "$in" >> "{directory}/calls.log"\n'
        f"echo '{{\"ok\": {'true' if code == 0 else 'false'}}}'\nexit {code}\n"
    )
    p.chmod(0o755)
    return p


def helper_calls(directory: Path) -> list[tuple[str, dict]]:
    f = directory / "calls.log"
    if not f.exists():
        return []
    out = []
    for line in f.read_text().splitlines():
        argv, _, stdin = line.partition("\t")
        out.append((argv, json.loads(stdin or "{}")))
    return out


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl not available for the local test certificate")
    d = tmp_path_factory.mktemp("tls")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=127.0.0.1",
            "-keyout",
            str(d / "key.pem"),
            "-out",
            str(d / "cert.pem"),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return d / "cert.pem", d / "key.pem"


class Server:
    """A local HTTPS server that records every request (method, path, headers, body)."""

    def __init__(self, tls, status=200, headers=None):
        self.requests: list[dict] = []
        owner = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                owner.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": self.rfile.read(n),
                    }
                )
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"thank")

            do_POST = do_GET = _any

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(tls[0]), str(tls[1]))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def client(tls) -> MH.OneClickClient:
    ctx = ssl.create_default_context(cafile=str(tls[0]))
    ctx.check_hostname = False  # the test certificate names 127.0.0.1 only as its CN
    return MH.OneClickClient(context=ctx, allow_private=True)


class NeverHTTP:
    """Asserts the HTTP client is never used."""

    calls = 0

    def post(self, url):
        NeverHTTP.calls += 1
        raise AssertionError("the HTTP client must not be called")

    def check(self, url):
        raise AssertionError("the HTTP client must not be called")


class Rig:
    def __init__(self, tmp: Path, *, http=None, helper_version="1.5.0", contacts=False):
        self.mail = MailFix(tmp / "Mail")
        self.libexec = tmp / "libexec"
        self.helper = fake_helper(self.libexec, helper_version)
        allow = tmp / "mail-allowlist.json"
        allow.write_text(json.dumps({"enabled": True, "accounts": [ACC]}))
        self.env = {
            "HARBOR_MAIL_ALLOWLIST": str(allow),
            "HARBOR_MAIL_ROOT": str(self.mail.root),
            "HARBOR_MAC_BIN": str(self.helper),
            "HARBOR_HOME": str(tmp),
        }
        self.ports = MW.WorkerPorts(self.env, http=http or NeverHTTP())
        self.ports.contacts_has = lambda a: contacts  # never the real AddressBook
        self.browser: list[tuple] = []

    def history(self, sender: str, *ages_days: float):
        for i, d in enumerate(ages_days):
            self.mail.add(
                ACC,
                "[Gmail]/All Mail",
                f"old{i}-{sender}",
                received=NOW - 60 - d * DAY,
                sender=sender,
                emlx=None,
                labels=("INBOX",),
            )


def db(tmp: Path):
    h = Harness(tmp / "h")
    return h


# ---- 1. Authentication-Results parsing -----------------------------------------------------------


@pytest.mark.parametrize(
    "value,method,result",
    [
        ("mx.google.com; spf=pass smtp.mailfrom=a@x.com", "spf", "pass"),
        ("mx.google.com; dkim=fail (bad sig) header.d=x.com", "dkim", "fail"),
        ("mx.google.com; spf=softfail (domain of transitioning) smtp.mailfrom=a@x.com", "spf", "softfail"),
        ("mx.google.com 1; dmarc=none header.from=x.com", "dmarc", "none"),
    ],
)
def test_auth_results_pass_fail_softfail_none(value, method, result):
    r = MH.parse_auth_results(value)
    assert r.authserv_id == "mx.google.com"
    assert [m.result for m in r.methods if m.name == method] == [result]


def test_auth_results_none_folded_and_unparsable():
    assert MH.parse_auth_results("mx.google.com; none").methods == ()
    folded = "mx.google.com;\r\n       dkim=pass\r\n header.d=x.com;\r\n\tdmarc=pass\r\n header.from=x.com"
    r = MH.parse_auth_results(folded)
    assert {m.name: m.result for m in r.methods} == {"dkim": "pass", "dmarc": "pass"}
    assert r.methods[0].props["header.d"] == "x.com"
    assert MH.parse_auth_results("") is None and MH.parse_auth_results(";;") is None
    assert MH.parse_auth_results("bad id!; spf=pass") is None


def test_multiple_headers_only_the_topmost_provider_block_is_trusted():
    forged = (
        "Authentication-Results",
        "mx.google.com; dkim=pass header.d=x.com; dmarc=pass header.from=x.com",
    )
    real = ("Authentication-Results", "mx.google.com; dkim=fail header.d=x.com; dmarc=fail header.from=x.com")
    other = ("Authentication-Results", "relay.example.net; dkim=pass header.d=x.com; dmarc=pass")
    # the provider's real header is on top; the sender's forged copy lower down is ignored
    t = MH.trusted_results([real, forged], "google")
    assert t["dkim"][0].result == "fail" and t["dmarc"][0].result == "fail"
    # a non-provider header above is skipped; a provider-looking one below a foreign one ends the block
    t = MH.trusted_results([other, real, ("X", "y"), other, forged], "google")
    assert t["dmarc"][0].result == "fail"
    # an iCloud message: one header per method, each its own authserv-id, all trusted
    ic = [
        ("Authentication-Results", "dmarc.icloud.com; dmarc=pass header.from=x.com"),
        ("Authentication-Results", "dkim-verifier.icloud.com; dkim=pass header.d=x.com"),
        ("Authentication-Results", "spf.icloud.com; spf=pass smtp.mailfrom=x.com"),
        ("Authentication-Results", "dmarc.icloud.com; dmarc=pass header.from=evil.com"),
    ]
    t = MH.trusted_results(ic, "icloud")
    assert sorted(t) == ["dkim", "dmarc", "spf"] and t["dmarc"][0].props["header.from"] == "x.com"
    # wrong provider for the account: nothing trusted -> fail
    assert MH.trusted_results([real], "icloud") == {}


def test_auth_check_missing_or_unparsable_counts_as_fail():
    hdrs = MH.split_headers(raw_message("m@x", auth="Authentication-Results: ???\r\n").encode())
    facts = MH.header_facts(hdrs, "google")
    ok, reasons = MA.auth_check(facts)
    assert not ok and "DMARC missing" in reasons


def test_registrable_copies_are_equal():
    for d in ("a.b.concertly.com", "x.co.uk", "mail.example.com.mx", "com", "", "x.y"):
        assert MA.registrable(d) == MH.registrable(d), d
    assert MA._SECOND_LEVEL == MH._SECOND_LEVEL


# ---- 2. history boundaries ---------------------------------------------------------------------------


def _found(count, days, auth=True):
    facts = {
        "sender": "a@shop.com",
        "sender_domain": "shop.com",
        "from_count": 1,
        "trusted_methods": ["dmarc"],
        "dmarc": [{"result": "pass" if auth else "fail", "header.from": "shop.com"}],
        "spf": [],
        "dkim": [],
    }
    received = NOW
    return {
        "facts": facts,
        "date_received": received,
        "history": {"count": count, "oldest": received - days * DAY if count else None, "wrote_to": False},
    }


@pytest.mark.parametrize(
    "count,days,want",
    [(1, 30, "spam"), (2, 30, "legitimate"), (2, 13.99, "spam"), (2, 14, "legitimate"), (0, 0, "spam")],
)
def test_history_boundaries(count, days, want):
    assert MA.verdict(_found(count, days))[0] == want


def test_contacts_or_written_to_counts_as_history_but_never_beats_auth():
    assert MA.verdict(_found(0, 0), in_contacts=True)[0] == "legitimate"
    f = _found(0, 0)
    f["history"]["wrote_to"] = True
    assert MA.verdict(f)[0] == "legitimate"
    assert MA.verdict(_found(5, 100, auth=False), in_contacts=True)[0] == "spam"


# ---- 3. the one-click client ---------------------------------------------------------------------


def test_client_refuses_http_credentials_and_private_hosts():
    c = MH.OneClickClient()
    for url, why in (
        ("http://example.com/u", "only https"),
        ("https://user:pw@example.com/u", "credentials"),
        ("https://127.0.0.1/u", "not a public address"),
        ("ftp://x/y", "only https"),
    ):
        with pytest.raises(MH.RefusedURL, match=why):
            c.post(url)
    assert c.calls == 0


def test_client_one_post_exact_body_no_cookies_no_redirects(tls):
    srv = Server(tls, status=302, headers={"Location": "https://evil.example/", "Set-Cookie": "sid=1"})
    try:
        c = client(tls)
        assert c.post(f"https://127.0.0.1:{srv.port}/u?t=1") == 302  # the redirect is not followed
        assert c.post(f"https://127.0.0.1:{srv.port}/u?t=2") == 302
        assert len(srv.requests) == 2 and all(r["method"] == "POST" for r in srv.requests)
        for r in srv.requests:
            assert r["body"] == b"List-Unsubscribe=One-Click"
            assert "Cookie" not in r["headers"] and "cookie" not in {k.lower() for k in r["headers"]}
        assert c.timeout == 10.0
    finally:
        srv.close()


# ---- 4. item 2 acceptance ------------------------------------------------------------------------------


def test_concertly_is_legitimate_one_post_and_junk_queued(tmp_path, tls):
    srv = Server(tls)
    try:
        rig = Rig(tmp_path, http=client(tls))
        rig.history("updates@concertly.com", 30, 20)
        mid = "evt-123@concertly.com"
        rig.mail.put(mid, raw_message(mid).replace("{port}", str(srv.port)), sender="updates@concertly.com")
        h = db(tmp_path)
        with h.db.tx() as c:
            res = MA.unsubscribe(c, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports, caller="shelly")
        assert res.ok, res.text
        assert res.data["verdict"] == "legitimate" and res.data["method"] == "one_click"
        assert len(srv.requests) == 1
        req = srv.requests[0]
        assert req["method"] == "POST" and req["body"] == b"List-Unsubscribe=One-Click"
        assert "Cookie" not in req["headers"]
        # junk goes to the helper (harbor-mac 1.5 handler), message id without angle brackets
        assert helper_calls(rig.libexec) == [("mail junk --input -", {"account": ACC, "message-id": mid})]
        att = h.db.one("SELECT * FROM unsubscribe_attempt")
        assert att["method"] == "one_click" and att["url_host"] == "127.0.0.1" and att["status_code"] == 200
        assert att["outcome"] == "sent" and att["person"] == P_ and att["scope"] == SCOPE
        assert "SECRET" not in json.dumps([dict(r) for r in h.db.query("SELECT * FROM unsubscribe_attempt")])
        rows = {r["action"]: r for r in h.db.query("SELECT * FROM mail_action")}
        assert rows["unsubscribe"]["outcome"] == "done" and rows["unsubscribe"]["verdict"] == "legitimate"
        assert rows["junk"]["outcome"] == "done" and rows["junk"]["undo_state"] == "available"
    finally:
        srv.close()


def test_concertly_with_helper_1_4_records_helper_too_old(tmp_path, tls):
    srv = Server(tls)
    try:
        rig = Rig(tmp_path, http=client(tls), helper_version="1.4.0")
        rig.history("updates@concertly.com", 30, 20)
        mid = "evt-124@concertly.com"
        rig.mail.put(mid, raw_message(mid).replace("{port}", str(srv.port)), sender="updates@concertly.com")
        res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
        assert res.ok and res.data["needs_setup"] is True
        assert helper_calls(rig.libexec) == []  # 1.4: not even started (version read from the binary)
        junk = [a for a in res.data["report"]["actions"] if a["action"] == "junk"][0]
        assert junk["outcome"] == "helper_too_old"
    finally:
        srv.close()


def test_lookalike_dkim_fail_is_spam_junk_and_block_zero_http(tmp_path):
    NeverHTTP.calls = 0
    rig = Rig(tmp_path)  # no history: an unknown sender is blocked at once (review r1 sf6)
    mid = "x1@concert1y.com"
    raw = raw_message(
        mid,
        sender="Concertly <updates@concert1y.com>",
        dkim_d="concert1y.com",
        auth=ar(
            "mx.google.com",
            "dkim=fail header.d=concert1y.com; spf=pass smtp.mailfrom=b@concert1y.com;"
            " dmarc=fail header.from=concert1y.com",
        ),
    ).replace("{port}", "443")
    rig.mail.put(mid, raw, sender="updates@concert1y.com")
    h = db(tmp_path)
    with h.db.tx() as c:
        res = MA.unsubscribe(c, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    assert res.data["verdict"] == "spam" and "DKIM fail" in res.data["reasons"]
    assert NeverHTTP.calls == 0  # the HTTP client was never called (one-click header present)
    calls = helper_calls(rig.libexec)
    assert [a for a, _ in calls] == ["mail junk --input -", "mail block --input -"]
    assert calls[1][1] == {"address": "updates@concert1y.com"}  # the helper names the rule (0117)
    assert MA.is_blocked(h.db.conn, P_, SCOPE, "Updates@Concert1y.com")
    att = h.db.one("SELECT * FROM unsubscribe_attempt")
    assert att["method"] == "none" and att["outcome"] == "skipped_spam" and att["url_host"] is None


def test_unknown_sender_with_one_click_is_spam_and_no_request(tmp_path):
    NeverHTTP.calls = 0
    rig = Rig(tmp_path)  # good signatures, but no history at all
    mid = "first@concertly.com"
    rig.mail.put(mid, raw_message(mid).replace("{port}", "443"), sender="updates@concertly.com")
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    assert res.data["verdict"] == "spam" and NeverHTTP.calls == 0
    assert "unknown sender (not enough history)" in res.data["reasons"]


def test_mailto_gives_the_approval_card_with_the_exact_payload(tmp_path):
    rig = Rig(tmp_path)
    cards = []
    rig.ports.card = lambda mail: cards.append(mail) or {"kind": "approval", "mail": mail}
    rig.history("news@shop.example.com", 60, 30)
    mid = "n1@shop.example.com"
    raw = raw_message(
        mid,
        sender="Shop <news@shop.example.com>",
        dkim_d="example.com",
        one_click=False,
        lu="<mailto:leave@lists.example.com?subject=unsubscribe%20me&body=please>",
        auth=ar(
            "mx.google.com",
            "dkim=pass header.d=example.com; spf=pass smtp.mailfrom=b@example.com;"
            " dmarc=pass header.from=shop.example.com",
        ),
    )
    rig.mail.put(mid, raw, sender="news@shop.example.com")
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    want = {
        "to": ["leave@lists.example.com"],
        "cc": [],
        "bcc": [],
        "subject": "unsubscribe me",
        "body": "please",
        "from": "",
    }
    assert res.ok and res.data["method"] == "mailto" and res.data["mail"] == want and cards == [want]
    assert res.data["report"]["attempts"][0]["outcome"] == "approval_pending"
    assert helper_calls(rig.libexec) == []  # nothing sent, nothing junked before his OK


def test_no_header_legitimate_goes_to_the_browser_with_a_throwaway_profile(tmp_path):
    rig = Rig(tmp_path)
    rig.history("updates@concertly.com", 30, 20)
    html = '<p>Hi</p><a href="https://www.concertly.com/unsubscribe?u=1">Unsubscribe</a>'
    mid = "nohdr@concertly.com"
    rig.mail.put(mid, raw_message(mid, lu=None, one_click=False, html=html), sender="updates@concertly.com")
    seen = []
    rig.ports.browser_open = lambda p, s, url, throwaway=False: (
        seen.append((p, s, url, throwaway)) or Result(True, "Unsubscribed on the page.", {})
    )
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    assert seen == [(P_, SCOPE, "https://www.concertly.com/unsubscribe?u=1", True)] and res.ok
    # when the browser contract answers "not available" (switched off or not set up): the no-op line
    rig2 = Rig(tmp_path / "b")
    rig2.history("updates@concertly.com", 30, 20)
    rig2.mail.put(
        mid, raw_message(mid, lu=None, one_click=False, html=html), sender="updates@concertly.com"
    )
    # 0117: an explicit fake (B1 is merged; tests never reach the real browser)
    rig2.ports.browser_open = lambda p, s, url, throwaway=False: Result(False, "x", {}, False)
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig2.ports)
    assert not res.ok and res.text == MA.NO_HEADER_LINE == "no unsubscribe header; I need the browser step"
    # a page link on another domain is refused
    rig3 = Rig(tmp_path / "c")
    rig3.history("updates@concertly.com", 30, 20)
    bad = '<a href="https://track.evil.example/unsubscribe">Unsubscribe</a>'
    rig3.mail.put(mid, raw_message(mid, lu=None, one_click=False, html=bad), sender="updates@concertly.com")
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig3.ports)
    assert not res.ok and "not on the sender's domain" in res.text


def test_delete_without_approval_is_refused_everywhere(tmp_path):
    rig = Rig(tmp_path)
    res = MA.delete(None, P_, SCOPE, account=ACC, message_id="m@x", approval=None, ports=rig.ports)
    assert not res.ok and res.data["error"] == "needs_approval" and helper_calls(rig.libexec) == []
    h = db(tmp_path)
    with h.db.tx() as c:
        res = MA.delete(c, P_, SCOPE, account=ACC, message_id="m@x", approval="ask-99", ports=rig.ports)
    assert not res.ok and "unknown approval" in res.text and helper_calls(rig.libexec) == []
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(conv["conversation_id"], "delete it", "mini-worker")
    ctx = act.CallContext("shelly", SCOPE, P_, "shelly", "chat", tid, conv["conversation_id"])
    out = h.service.engine_desk.call(ctx, "mail_delete", {"message_id": "m@x", "account": ACC})
    assert out.status == "needs_approval" and out.ask["kind"] == "approval"
    # even his own command asks
    own = h.service.engine_desk.command_context(conv["conversation_id"])
    assert h.service.engine_desk.call(own, "mail_delete", {"message_id": "m@x"}).status == "needs_approval"


def test_delete_after_approval_writes_the_helper_approval_bound_to_the_payload(tmp_path):
    from agent_harbor.ask import action_hash

    h = db(tmp_path)
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(conv["conversation_id"], "delete it", "mini-worker")
    ctx = act.CallContext("shelly", SCOPE, P_, "shelly", "chat", tid, conv["conversation_id"])
    args = {"message_id": "m@x", "account": ACC}
    ahash = action_hash(act.TOOL, act.canonical("mail_delete", args))
    now = datetime.now(UTC)
    with h.db.tx() as c:
        cur = c.execute(
            "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
            " payload_hash, action_hash, status, answer_choice, answered_by, answered_at, created_at,"
            " expires_at) VALUES (?,?,?,?,?, 'approval', 'Delete?', 'h', ?, 'answered', 'approve',"
            " ?, ?, ?, ?)",
            (
                tid,
                conv["conversation_id"],
                "mini-worker",
                "shelly",
                SCOPE,
                ahash,
                f"telegram:{AUTH}",
                now.isoformat().replace("+00:00", "Z"),
                now.isoformat().replace("+00:00", "Z"),
                (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            ),
        )
        ask_id = cur.lastrowid
    out = h.service.engine_desk.call(ctx, "mail_delete", args)
    assert out.status == "ok", out.text
    appr = out.data["approval_id"]
    row = h.db.one("SELECT * FROM harbor_mac_approval WHERE approval_id=?", (appr,))
    assert row["action"] == "mail.delete" and row["decision"] == "approved"
    assert row["payload_hash"] == MA.delete_hash(ACC, "m@x") == MA.delete_hash(ACC, "<m@x>")
    assert MA.check_approval(h.db.conn, appr, ACC, "m@x") is None
    assert "another message" in MA.check_approval(h.db.conn, appr, ACC, "other@x")
    assert "owner" in MA.check_approval(h.db.conn, appr, ACC, "m@x", owner_user_id=1)
    q = h.db.one("SELECT * FROM mail_action WHERE action='delete'")
    assert q["outcome"] == "queued" and q["approval_id"] == appr and q["level"] == "ask"
    # the same approval is used once
    assert h.service.engine_desk.call(ctx, "mail_delete", args).status == "needs_approval"
    # the worker runs the helper with the approval and reports; the approval is burnt
    rig = Rig(tmp_path / "w")
    res = MA.delete(
        None,
        P_,
        SCOPE,
        account=ACC,
        message_id="m@x",
        approval=appr,
        ports=rig.ports,
        queued_id=q["action_id"],
    )
    assert res.ok and helper_calls(rig.libexec) == [
        (f"mail delete --approval {appr} --input -", {"account": ACC, "message-id": "m@x"})
    ]
    rep = h.service.engine_desk.call(ctx, "mail_delete", {**args, "report": res.data["report"]})
    assert rep.status == "ok", rep.text
    assert h.db.one("SELECT outcome FROM mail_action WHERE action_id=?", (q["action_id"],))[0] == "done"
    assert h.db.one("SELECT used_at FROM engine_approval WHERE approval_id=?", (appr,))[0] is not None
    assert ask_id


def test_triage_filters_a_blocked_sender_before_the_model(tmp_path):
    h = db(tmp_path)
    jid = EngineStore(h.db).create_job(
        JobSpec(
            caller="shelly",
            scope=SCOPE,
            owner=P_,
            creator=P_,
            kind="watch",
            title="Mail",
            schedule="every 5m",
            tz="UTC",
            config={"source": "mail", "accounts": [ACC]},
        )
    )
    report = {
        "actions": [{"action": "block", "sender": "spam@bad.example", "outcome": "helper_too_old"}],
        "blocks": [{"address": "spam@bad.example", "kind": "address"}],
        "attempts": [],
        "removed": [],
    }
    with h.db.tx() as c:
        MA.write_report(c, report, person=P_, scope=SCOPE, caller="shelly", owner=P_)
    lease = EP._watch_lease(h.db.conn, {"job_id": jid, "run_id": None})
    assert lease["config"]["ignore_senders"] == ["spam@bad.example"]
    m = MS.MailMessage(1, ACC, "INBOX", "<z@bad>", "hi", "Spam@Bad.example", "X", None, NOW, None)
    assert P.filter_reason(m, lease["config"]) == "ignored sender"
    ok = MS.MailMessage(2, ACC, "INBOX", "<y@ok>", "hi", "friend@ok.example", "Y", None, NOW, None)
    assert P.filter_reason(ok, lease["config"]) is None
    # another scope's block does not leak
    assert MA.lease_filter(h.db.conn, "maria", "personal:maria", {}) == {}


# ---- 5. ledger and [Undo] -------------------------------------------------------------------------------


def _owner_ctx(h):
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    return act.CallContext("shelly", SCOPE, P_, P_, "words", None, conv["conversation_id"])


def test_junk_ledger_and_undo(tmp_path):
    h = db(tmp_path)
    desk = h.service.engine_desk
    rig = Rig(tmp_path)
    rig.mail.put("j1@x.example", raw_message("j1@x.example"), sender="updates@concertly.com")
    res = MA.junk(None, P_, SCOPE, account=ACC, message_id="j1@x.example", ports=rig.ports)
    assert res.ok
    out = desk.call(
        _owner_ctx(h),
        "mail_junk",
        {"message_id": "j1@x.example", "account": ACC, "report": res.data["report"]},
    )
    assert out.status == "ok" and out.undo, out.text
    row = h.db.one("SELECT * FROM mail_action WHERE action='junk'")
    assert row["outcome"] == "done" and row["undo_state"] == "available" and row["caller"] == "shelly"
    assert row["person"] == P_ and row["scope"] == SCOPE and row["sender"] == "updates@concertly.com"
    line = h.db.one("SELECT * FROM outbound_message WHERE kind='engine' ORDER BY id DESC LIMIT 1")
    assert "Undo" in (line["reply_markup"] or "")
    text, ok = desk.undo(AUTH, AUTH, "private", out.undo)
    assert ok, text
    assert h.db.one("SELECT undo_state FROM mail_action WHERE action='junk'")[0] == "undone"
    q = h.db.one("SELECT * FROM mail_action WHERE action='unjunk'")
    assert q["outcome"] == "queued" and q["origin"] == "undo"
    # the worker drains the queue (harbor-mail pending) and reports onto the queued row
    res2 = MA.unjunk(
        None, P_, SCOPE, account=ACC, message_id="j1@x.example", ports=rig.ports, queued_id=q["action_id"]
    )
    assert (
        desk.call(
            _owner_ctx(h),
            "mail_unjunk",
            {"message_id": "j1@x.example", "account": ACC, "report": res2.data["report"]},
        ).status
        == "ok"
    )
    assert h.db.one("SELECT outcome FROM mail_action WHERE action_id=?", (q["action_id"],))[0] == "done"
    assert [a for a, _ in helper_calls(rig.libexec)] == ["mail junk --input -", "mail unjunk --input -"]


def test_block_ledger_and_undo(tmp_path):
    h = db(tmp_path)
    desk = h.service.engine_desk
    out = desk.call(_owner_ctx(h), "mail_block", {"address": "Spam@Bad.example"})  # no report: queued
    assert out.status == "ok" and out.undo, out.text
    assert MA.is_blocked(h.db.conn, P_, SCOPE, "spam@bad.example")
    blk = h.db.one("SELECT * FROM sender_block")
    assert blk["rule_name"] == "Agent Harbor block: spam@bad.example" and blk["status"] == "active"
    assert h.db.one("SELECT outcome FROM mail_action WHERE action='block'")[0] == "queued"
    text, ok = desk.undo(AUTH, AUTH, "private", out.undo)
    assert ok, text
    assert not MA.is_blocked(h.db.conn, P_, SCOPE, "spam@bad.example")
    assert h.db.one("SELECT status FROM sender_block")[0] == "removed"
    assert h.db.one("SELECT outcome FROM mail_action WHERE action='unblock'")[0] == "queued"
    # a second tap undoes once
    assert desk.undo(AUTH, AUTH, "private", out.undo)[0] == "Already undone."
    listed = desk.call(_owner_ctx(h), "mail_block_list", {"queued": True})
    assert [q["action"] for q in listed.data["queued"]] == ["block", "unblock"]


def test_coordinator_refuses_a_report_that_unsubscribes_spam(tmp_path):
    h = db(tmp_path)
    bad = {
        "actions": [{"action": "unsubscribe", "message_id": "m", "verdict": "spam", "outcome": "done"}],
        "attempts": [
            {
                "message_id": "m",
                "verdict": "spam",
                "method": "one_click",
                "outcome": "sent",
                "status_code": 200,
            }
        ],
    }
    out = h.service.engine_desk.call(_owner_ctx(h), "mail_unsubscribe", {"message_id": "m", "report": bad})
    assert out.status == "refused" and h.db.one("SELECT COUNT(*) FROM unsubscribe_attempt")[0] == 0


# ---- 6. switches, CLI, preview ---------------------------------------------------------------------


def test_switch_and_hard_off_stop_every_action(tmp_path, _switches, monkeypatch):
    rig = Rig(tmp_path)
    _switches.write_text(json.dumps({"mail_actions": False}))
    assert MA.junk(None, P_, SCOPE, account=ACC, message_id="m", ports=rig.ports).data["error"] == "off"
    _switches.write_text("{}")
    (tmp_path / "engine-connectors.json").write_text(json.dumps({"mail_actions": False}))
    for res in (
        MA.block(None, P_, SCOPE, address="a@b.example", ports=rig.ports),
        MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id="m", ports=rig.ports),
        MA.delete(None, P_, SCOPE, account=ACC, message_id="m", approval="ask-1", ports=rig.ports),
    ):
        assert not res.ok and "engine-connectors" in res.text
    assert helper_calls(rig.libexec) == []
    h = db(tmp_path)
    assert (
        h.service.engine_desk.call(_owner_ctx(h), "mail_block", {"address": "a@b.example"}).status
        == "refused"
    )
    assert MW.main(["junk", "--message-id", "m"], env=rig.env, ports=rig.ports) == 4


def test_cli_auth_and_helper_too_old_exit_3(tmp_path, capsys):
    rig = Rig(tmp_path, helper_version="1.4.0")
    rig.history("updates@concertly.com", 30, 20)
    rig.mail.put("c1@concertly.com", raw_message("c1@concertly.com"), sender="updates@concertly.com")
    assert MW.main(["auth", "--message-id", "<c1@concertly.com>"], env=rig.env, ports=rig.ports) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "legitimate" and out["untrusted"] is True and "report" not in out
    assert MW.main(["junk", "--message-id", "c1@concertly.com"], env=rig.env, ports=rig.ports) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["needs_setup"] is True and out["recorded"] is False
    assert MW.main(["delete", "--message-id", "c1@concertly.com"], env=rig.env, ports=rig.ports) == 4
    assert MW.main(["block", "--address", "not an address"], env=rig.env, ports=rig.ports) == 4


def test_preview_gives_the_verdict_and_takes_no_action(tmp_path):
    rig = Rig(tmp_path)
    rig.history("updates@concertly.com", 30, 20)
    rig.mail.put("p1@concertly.com", raw_message("p1@concertly.com"), sender="updates@concertly.com")
    out = MW.preview_run(
        None, {"args": {"message_id": "p1@concertly.com"}, "person": P_, "scope": SCOPE}, ports=rig.ports
    )
    assert out["model_run"] is False and out["text"].startswith("verdict: legitimate")
    assert "no action taken" in out["text"] and helper_calls(rig.libexec) == []


def test_never_opens_attachments_or_reads_the_body_for_the_verdict(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.history("updates@concertly.com", 30, 20)
    rig.mail.put("a1@concertly.com", raw_message("a1@concertly.com"), sender="updates@concertly.com")
    found = rig.ports.lookup(ACC, "a1@concertly.com")
    assert found["html_link"] is None and "body" not in json.dumps(found["facts"]).lower()
    assert found["history"]["count"] == 2 and found["facts"]["provider"] == "google"


def test_reports_cannot_smuggle_blocks_and_unblock_works_while_off(tmp_path, _switches):
    h = db(tmp_path)
    desk = h.service.engine_desk
    smuggle = {
        "actions": [{"action": "junk", "message_id": "m", "outcome": "done"}],
        "blocks": [{"address": "friend@ok.example"}],
    }
    out = desk.call(_owner_ctx(h), "mail_junk", {"message_id": "m", "report": smuggle})
    assert out.status == "refused" and h.db.one("SELECT COUNT(*) FROM sender_block")[0] == 0
    assert desk.call(_owner_ctx(h), "mail_block", {"address": "x@bad.example"}).status == "ok"
    _switches.write_text(json.dumps({"mail_actions": False}))
    assert desk.call(_owner_ctx(h), "mail_block", {"address": "y@bad.example"}).status == "refused"
    assert desk.call(_owner_ctx(h), "mail_unblock", {"address": "x@bad.example"}).status == "ok"
    assert not MA.is_blocked(h.db.conn, P_, SCOPE, "x@bad.example")


# ---- integration 0117 (fix f): the regular mail run drains the queue -----------------------------------


def _mail_job(h) -> int:
    return EngineStore(h.db).create_job(
        JobSpec(caller="shelly", scope=SCOPE, owner=P_, creator=P_, kind="watch", title="Mail",
                schedule="every 5m", tz="UTC", config={"source": "mail", "accounts": [ACC]})
    )


def test_mail_watch_run_drains_queued_block_and_unblock_without_a_session(tmp_path, monkeypatch):
    import dataclasses

    from agent_harbor.worker import engine_email as W

    h = db(tmp_path)
    desk = h.service.engine_desk
    jid = _mail_job(h)
    out = desk.call(_owner_ctx(h), "mail_block", {"address": "Spam@Bad.example"})  # queued (no report)
    desk.undo(AUTH, AUTH, "private", out.undo)  # a queued unblock too
    lease = EP._watch_lease(h.db.conn, {"job_id": jid, "run_id": None})
    queued = lease["mail_actions"]["queued"]
    assert [q["action"] for q in queued] == ["block", "unblock"] and lease["mail_actions"]["scope"] == SCOPE
    # worker: the watch step runs them through the helper (fake 1.5), helper's input shape
    rig = Rig(tmp_path)
    for k, v in rig.env.items():
        monkeypatch.setenv(k, v)
    s = dataclasses.replace(W.EngineSettings.from_env({}), helper=rig.helper, mail_root=rig.mail.root)
    drained = W._drain_mail_actions(lease, s)
    assert [d["op"] for d in drained["done"]] == ["mail_block", "mail_unblock"] and not drained["needs_setup"]
    assert helper_calls(rig.libexec) == [
        ("mail block --input -", {"address": "spam@bad.example"}),
        ("mail unblock --input -", {"address": "spam@bad.example"}),
    ]
    # coordinator: the completion writes the reports onto the queued rows (no new rows)
    n0 = h.db.one("SELECT COUNT(*) FROM mail_action")[0]
    h.service.email._record_watch({"job_id": jid, "run_id": None}, "mini-worker", True,
                                  {"mail_actions": drained}, None)
    rows = h.db.query(
        "SELECT action, outcome FROM mail_action WHERE action IN ('block','unblock') ORDER BY action_id"
    )
    assert [(r["action"], r["outcome"]) for r in rows] == [("block", "done"), ("unblock", "done")]
    assert h.db.one("SELECT COUNT(*) FROM mail_action")[0] == n0
    assert EP._watch_lease(h.db.conn, {"job_id": jid, "run_id": None}).get("mail_actions") is None


def test_mail_run_drain_honours_switch_old_helper_budget_and_scope(tmp_path, monkeypatch):
    h = db(tmp_path)
    desk = h.service.engine_desk
    desk.call(_owner_ctx(h), "mail_block", {"address": "a@bad.example"})
    desk.call(_owner_ctx(h), "mail_block", {"address": "b@bad.example"})
    q = MA.lease_queue(h.db.conn, P_, SCOPE)["mail_actions"]["queued"]
    assert len(q) == 2 and MA.lease_queue(h.db.conn, "maria", "personal:maria") == {}
    # an old helper: the drain stops quietly, nothing is called, nothing to write, rows stay queued
    old = Rig(tmp_path / "old", helper_version="1.4.0")
    res = MA.run_queued(old.ports, P_, SCOPE, q)
    assert res == {"done": [], "needs_setup": True, "left": 2} and helper_calls(old.libexec) == []
    with h.db.tx() as c:
        assert MA.apply_drained(c, person=P_, scope=SCOPE, caller="shelly", owner=P_, drained=res) == 0
    assert {r[0] for r in h.db.query("SELECT outcome FROM mail_action WHERE action='block'")} == {"queued"}
    assert h.db.one("SELECT COUNT(*) FROM outbound_message WHERE text LIKE '%failed%'")[0] == 0
    # the overall budget: the second item waits for the next run
    rig = Rig(tmp_path / "w")
    ticks = iter([0.0, 0.0, 999.0])
    res = MA.run_queued(rig.ports, P_, SCOPE, q, budget_s=60, clock=lambda: next(ticks))
    assert len(res["done"]) == 1 and res["left"] == 1
    # a report may only touch this person's queued rows
    with h.db.tx() as c:
        assert MA.apply_drained(c, person="maria", scope="personal:maria", caller="shelly", owner="maria",
                                drained=res) == 0
        assert MA.apply_drained(c, person=P_, scope=SCOPE, caller="shelly", owner=P_, drained=res) == 1
    # switch off: nothing leased, nothing run
    sw = tmp_path / "off.json"
    sw.write_text(json.dumps({"mail_actions": False}))
    SW.set_path(sw)
    assert MA.lease_queue(h.db.conn, P_, SCOPE) == {}
    assert MA.run_queued(rig.ports, P_, SCOPE, q)["done"] == []


def test_mail_auth_preview_from_the_environment_never_reads_the_real_mail_store():
    """0117 fix i: with the test environment (conftest: missing allowlist), the mail_auth preview's
    real ports stop at "not set up" before the Mail store or Contacts are opened."""
    rep = MW.preview_run(None, {"args": {"message_id": "x@y.example"}, "person": P_, "scope": SCOPE})
    assert rep["model_run"] is False and "not set up" in rep["text"].lower().replace("_", " "), rep


# ---- review r1 (0117 fix pass) ---------------------------------------------------------------------


def test_r1_sf4_a_second_list_unsubscribe_header_on_top_refuses_one_click(tmp_path):
    NeverHTTP.calls = 0
    rig = Rig(tmp_path)
    rig.history("updates@concertly.com", 40, 30, 20)
    mid = "dup@concertly.com"
    top = "List-Unsubscribe: <https://evil.example/u>\r\n"
    raw = raw_message(mid, extra_top=top).replace("{port}", "443")
    rig.mail.put(mid, raw, sender="updates@concertly.com")
    found = rig.ports.lookup(ACC, mid)
    assert found["facts"]["list_unsubscribe_duplicated"] and not found["facts"]["one_click"]
    plan = MA.unsubscribe_plan(found, "legitimate")
    assert plan["method"] == "none" and plan["outcome"] == "refused" and "more than one" in plan["reason"]
    res = MA.unsubscribe(None, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    assert res.data["verdict"] == "legitimate" and NeverHTTP.calls == 0


def test_r1_sf5_results_below_the_providers_received_line_are_not_trusted():
    real = ("Authentication-Results", "spf.icloud.com; spf=pass smtp.mailfrom=x.com")
    planted = ("Authentication-Results", "dmarc.icloud.com; dmarc=pass header.from=x.com")
    recv = ("Received", "from mail.x.com by mx.icloud.com")
    t = MH.trusted_results([("Received", "by internal"), real, recv, planted], "icloud")
    assert sorted(t) == ["spf"]  # the Received line above the block is skipped, the one below ends it


def test_r1_sf6_a_spoofed_known_sender_is_junked_only_and_blocking_asks_first(tmp_path):
    NeverHTTP.calls = 0
    rig = Rig(tmp_path)
    rig.history("andy@example.com", 40, 30, 20)  # her real mail history
    mid = "phish@example.com"
    raw = raw_message(
        mid,
        sender="Andy <andy@example.com>",
        dkim_d="evil.example",
        auth=ar("mx.google.com", "dkim=fail header.d=example.com; spf=fail smtp.mailfrom=a@evil.example;"
                " dmarc=fail header.from=example.com"),
    ).replace("{port}", "443")
    rig.mail.put(mid, raw, sender="andy@example.com")
    h = db(tmp_path)
    with h.db.tx() as c:
        res = MA.unsubscribe(c, P_, SCOPE, account=ACC, message_id=mid, ports=rig.ports)
    assert res.data["verdict"] == "spam" and res.data["block_needs_ok"] == "andy@example.com"
    assert [a for a, _ in helper_calls(rig.libexec)] == ["mail junk --input -"]  # no block
    assert not MA.is_blocked(h.db.conn, P_, SCOPE, "andy@example.com")
    assert "I did not block andy@example.com" in res.text and NeverHTTP.calls == 0
    # any block of that address now needs his OK (an Ask approval of exactly the address)
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(conv["conversation_id"], "block her", "mini-worker")
    ctx = act.CallContext("shelly", SCOPE, P_, "shelly", "chat", tid, conv["conversation_id"])
    out = h.service.engine_desk.call(ctx, "mail_block", {"address": "andy@example.com"})
    assert out.status == "needs_approval" and out.ask["kind"] == "approval"
    assert "may be spoofed" in out.ask["question"] + " " + out.ask["why"]  # 0143d: reasons in why
    assert not MA.is_blocked(h.db.conn, P_, SCOPE, "andy@example.com")
    # an address with no held block keeps the old behaviour
    assert h.service.engine_desk.call(ctx, "mail_block", {"address": "x@bad.example"}).status == "ok"


def test_r1_sf6_cli_unsubscribe_posts_the_ask_for_a_known_sender(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path)
    calls, asks = [], []

    def fake_engine(op, args, env=None):
        calls.append((op, args))
        if op == "mail_block":
            return 200, {"status": "needs_approval", "ask": {"kind": "approval", "question": "q"}}
        return 200, {"status": "ok", "text": "recorded"}

    monkeypatch.setattr(MW, "engine_call", fake_engine)
    monkeypatch.setattr(MW, "write_ask", lambda ask, env=None: asks.append(ask))
    rig.history("andy@example.com", 40, 30, 20)
    mid = "phish2@example.com"
    bad = ar("mx.google.com", "dkim=fail header.d=x.com")
    raw = raw_message(mid, sender="Andy <andy@example.com>", auth=bad)
    rig.mail.put(mid, raw.replace("{port}", "443"), sender="andy@example.com")
    code = MW.main(["unsubscribe", "--message-id", mid], env=rig.env, ports=rig.ports)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ("mail_block", {"address": "andy@example.com"}) in calls
    assert asks == [{"kind": "approval", "question": "q"}]
    assert out["block_ask"] is True and "End your turn" in out["message"] and code == 0


def test_r1_sf7_the_delete_card_names_from_subject_and_date(tmp_path):
    h = db(tmp_path)
    now = h.db.now()
    with h.db.tx() as c:
        cur = c.execute(
            "INSERT INTO seen_item (caller, scope, owner, source, external_id, first_seen_at)"
            " VALUES ('shelly', ?, ?, 'mail:acc', 'del@x.example', ?)",
            (SCOPE, P_, now),
        )
        c.execute(
            "INSERT INTO mail_item (item_id, caller, scope, owner, account, mailbox, message_id,"
            " sender_address, sender_name, subject, date_received, state, created_at)"
            " VALUES (?, 'shelly', ?, ?, ?, 'INBOX', 'del@x.example', 'boss@x.example', 'The Boss',"
            " 'Quarterly\nnumbers', 1793000000, 'triaged', ?)",
            (cur.lastrowid, SCOPE, P_, ACC, now),
        )
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = h.db.create_task(conv["conversation_id"], "delete it", "mini-worker")
    ctx = act.CallContext("shelly", SCOPE, P_, "shelly", "chat", tid, conv["conversation_id"])
    out = h.service.engine_desk.call(ctx, "mail_delete", {"message_id": "del@x.example", "account": ACC})
    q = out.ask["question"]
    assert out.status == "needs_approval"
    assert "The Boss <boss@x.example>" in q and 'Subject "Quarterly numbers"' in q and "2026-" in q
    unknown = h.service.engine_desk.call(ctx, "mail_delete", {"message_id": "other@x.example"})
    assert "From and Subject are unknown" in unknown.ask["question"]


def test_r1_minor_shared_address_space_is_not_public_and_mailto_subject_is_one_line(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("100.64.0.10", 443))])
    with pytest.raises(MH.RefusedURL, match="not a public address"):
        MH.OneClickClient().post("https://tailnet.example/u")
    m = MA.mailto_mail("mailto:u@list.example?subject=stop%0D%0ABcc:%20x@y.z&body=a%0Ab")
    assert m["subject"] == "stop Bcc: x@y.z" and "\n" in m["body"]
