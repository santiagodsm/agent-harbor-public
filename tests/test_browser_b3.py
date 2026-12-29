"""Task 0111 (B3): browser viewer, POST /v1/browser/verify and /grant, the [Watch] card
(the design notes, 7.3, 7.5, 14 tests 1, 2, 11).

No browser, no bound port: the viewer runs on fakes (host, page ops, coordinator client) and on
socket.socketpair(); the coordinator runs in-process through FastAPI's TestClient."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import threading
import time
from concurrent.futures import Future
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness

from agent_harbor.browser import viewer as V
from agent_harbor.coordinator import browser_api as BA
from agent_harbor.coordinator.api import create_app
from agent_harbor.db.repository import iso

BOT = "123456:test-only-personal-bot"  # test values, not real tokens
OTHER_BOT = "654321:test-only-other-bot"
SCOPE, PERSON = "personal", "owner"


# ---- coordinator fixtures ----------------------------------------------------------------------------


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def _client(h, bots=None) -> TestClient:
    app = create_app(
        h.service, {MINI_TOKEN: "mini-worker"}, bot_tokens={"personal": BOT} if bots is None else bots
    )
    return TestClient(app, headers={"Authorization": f"Bearer {MINI_TOKEN}"}, client=("127.0.0.1", 50000))


def _task(h, chat_id=AUTH, thread=7, status="running") -> int:
    now = h.db.now()
    with h.db.tx() as c:
        conv = c.execute(
            "INSERT INTO conversation (chat_id, message_thread_id, title, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (chat_id, thread, "t", now, now),
        ).lastrowid
        tid = c.execute(
            "INSERT INTO task (conversation_id, kind, prompt, status, created_at, updated_at)"
            " VALUES (?, 'chat', 'p', ?, ?, ?)",
            (conv, status, now, now),
        ).lastrowid
        c.execute(
            "INSERT INTO execution (task_id, agent_id, fencing_token, status, leased_at, lease_expires_at)"
            " VALUES (?, 'mini-worker', 1, 'running', ?, ?)",
            (tid, now, now),
        )
    return int(tid)


def _ask(h, task_id, status="pending") -> int:
    now = h.db.now()
    conv = h.db.one("SELECT conversation_id FROM task WHERE task_id=?", (task_id,))[0]
    with h.db.tx() as c:
        return int(
            c.execute(
                "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
                " payload_hash, status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, conv, "mini-worker", "shelly", SCOPE, "takeover", "q", "0" * 64, status, now, now),
            ).lastrowid
        )


def _session(h, task_id, closed=False, deadline_s=3600) -> int:
    now = h.db.clock()
    with h.db.tx() as c:
        return int(
            c.execute(
                "INSERT INTO browser_session (caller, scope, owner, person, task_id, profile_key,"
                " deadline_at, started_at, closed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "shelly",
                    SCOPE,
                    PERSON,
                    PERSON,
                    task_id,
                    PERSON,
                    iso(now + timedelta(seconds=deadline_s)),
                    iso(now),
                    iso(now) if closed else None,
                ),
            ).lastrowid
        )


def _grant(h, task_id, mode="takeover", scope=SCOPE, ask_id=None, session_id=None, life_s=1200):
    return BA.create_grant(
        h.db,
        caller="shelly",
        scope=scope,
        owner=PERSON,
        person=PERSON,
        task_id=task_id,
        mode=mode,
        site="example.com",
        expires_at=h.db.clock() + timedelta(seconds=life_s),
        reason="captcha" if mode == "takeover" else "watch",
        ask_id=ask_id,
        session_id=session_id,
    )


def _init(h, user_id=AUTH, bot=BOT, age_s=0, **extra) -> str:
    fields = {
        "auth_date": str(int(h.db.clock().timestamp()) - age_s),
        "query_id": "AAH-test",
        "user": json.dumps({"id": user_id, "first_name": "S"}),
        **extra,
    }
    return BA.sign_init_data(fields, bot)


def _verify(c, token, init, task_id, action="open", scope=SCOPE, **kw):
    body = {"token": token, "init_data": init, "person": PERSON, "scope": scope, "task_id": task_id}
    return c.post("/v1/browser/verify", json={**body, "action": action, "tailnet_login": "s@x", **kw})


def _reasons(h) -> list[str]:
    rows = h.db.query(
        "SELECT metadata FROM audit_event WHERE operation='browser.verify' AND result='refused'"
    )
    return [json.loads(r[0])["reason"] for r in rows]


# ---- initData HMAC (design 7.2 step 3; test 1) -------------------------------------------------------


def test_initdata_good_and_tampered(h):
    now = h.db.clock()
    good = _init(h)
    assert BA.check_init_data(good, BOT, now).ok
    assert BA.check_init_data(good, BOT, now).user_id == AUTH
    tampered = good.replace("AAH-test", "AAH-tesT")
    assert BA.check_init_data(tampered, BOT, now).reason == "bad signature"
    assert BA.check_init_data(good, OTHER_BOT, now).reason == "bad signature"
    assert BA.check_init_data(good, OTHER_BOT, now, other_tokens=(BOT,)).reason == "wrong bot"
    no_hash = "&".join(p for p in good.split("&") if not p.startswith("hash="))
    assert BA.check_init_data(no_hash, BOT, now).reason == "no hash"
    no_user = BA.sign_init_data({"auth_date": str(int(now.timestamp())), "query_id": "q"}, BOT)
    assert BA.check_init_data(no_user, BOT, now).reason == "no user"
    dup = good + "&query_id=again"
    assert BA.check_init_data(dup, BOT, now).reason == "malformed initData"
    assert BA.check_init_data(good, None, now).reason == "no bot for this scope"


def test_initdata_stale_and_future(h):
    now = h.db.clock()
    assert BA.check_init_data(_init(h, age_s=16 * 60), BOT, now).reason == "stale initData"
    assert BA.check_init_data(_init(h, age_s=14 * 60), BOT, now).ok
    assert BA.check_init_data(_init(h, age_s=-120), BOT, now).reason == "auth_date in the future"
    assert BA.check_init_data(_init(h, age_s=-30), BOT, now).ok  # clock skew under 60 s


def test_verify_endpoint_good_bad_stale_future_wrong_user_wrong_bot(h):
    c = _client(h, {"personal": BOT, "family": OTHER_BOT})
    tid = _task(h)
    gid, token = _grant(h, tid, ask_id=_ask(h, tid))
    for init in (
        _init(h).replace("AAH-test", "AAH-x"),  # bad
        _init(h, age_s=16 * 60),  # stale
        _init(h, age_s=-120),  # future
        _init(h, user_id=STRANGER),  # wrong user (signed correctly, not an answerer)
        _init(h, bot=OTHER_BOT),  # signed by the other bot
    ):
        r = _verify(c, token, init, tid)
        assert r.status_code == 403 and r.json()["ok"] is False
    assert _reasons(h) == [
        "bad signature",
        "stale initData",
        "auth_date in the future",
        "user is not an answerer of this scope",
        "wrong bot",
    ]
    g = h.db.one("SELECT opened_at FROM browser_grant WHERE grant_id=?", (gid,))
    assert g["opened_at"] is None  # nothing refused opened the grant
    r = _verify(c, token, _init(h), tid)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["mode"] == "takeover" and d["grant_id"] == gid and d["user_id"] == AUTH
    g = h.db.one("SELECT * FROM browser_grant WHERE grant_id=?", (gid,))
    assert g["opened_by"] == AUTH and g["tailnet_login"] == "s@x" and g["opened_at"]
    # session = 15 minutes from first open (grant had 20)
    assert abs(d["expires_at"] - (h.db.clock().timestamp() + 15 * 60)) < 2
    ok = h.db.query("SELECT result FROM audit_event WHERE operation='browser.verify' AND result='ok'")
    assert len(ok) == 1
    # nothing secret in the audit trail
    dump = "\n".join(h.db.conn.iterdump())
    assert token not in dump and "hash=" not in dump and BOT not in dump


def test_verify_without_bot_token_fails_closed(h):
    c = _client(h, {})
    tid = _task(h)
    _gid, token = _grant(h, tid, ask_id=_ask(h, tid))
    assert _verify(c, token, _init(h), tid).status_code == 403
    assert _reasons(h) == ["no bot for this scope"]


def test_family_scope_needs_the_family_bot(h):
    c = _client(h)  # personal bot only
    tid = _task(h)
    _gid, token = _grant(h, tid, scope="family:household", mode="watch")
    assert _verify(c, token, _init(h), tid, scope="family:household").status_code == 403
    assert _reasons(h) == ["no bot for this scope"]


# ---- grants (test 2) ---------------------------------------------------------------------------------


def test_token_stored_as_hash_only(h):
    tid = _task(h)
    gid, token = _grant(h, tid, ask_id=_ask(h, tid))
    assert V.TOKEN_RE.fullmatch(token) and len(token) == 43
    row = h.db.one("SELECT token_hash FROM browser_grant WHERE grant_id=?", (gid,))
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in "\n".join(h.db.conn.iterdump())


def test_grant_refusals_wrong_token_other_scope_expired_not_parked(h):
    c = _client(h)
    tid = _task(h)
    ask = _ask(h, tid)
    _gid, token = _grant(h, tid, ask_id=ask)
    assert _verify(c, "A" * 43, _init(h), tid).status_code == 403  # wrong token
    assert _verify(c, token, _init(h), tid, scope="project:x").status_code == 403  # other scope
    assert _verify(c, token, _init(h), tid + 999).status_code == 403  # other task
    h.clock.advance(21 * 60)
    assert _verify(c, token, _init(h), tid).status_code == 403  # expired
    _g2, t2 = _grant(h, tid, ask_id=ask)
    with h.db.tx() as cx:
        cx.execute("UPDATE ask_request SET status='answered' WHERE ask_id=?", (ask,))
    assert _verify(c, t2, _init(h), tid).status_code == 403  # task no longer parked on the Ask
    assert _reasons(h) == [
        "no such grant",
        "grant of another person, scope or task",
        "grant of another person, scope or task",
        "grant expired",
        "task is not parked on this takeover",
    ]


def test_hand_back_is_single_use_and_the_token_dies(h):
    c = _client(h)
    tid = _task(h)
    gid, token = _grant(h, tid, ask_id=_ask(h, tid))
    seen = []
    saved = list(BA.HAND_BACK_HOOKS)
    BA.HAND_BACK_HOOKS[:] = [lambda svc, g, state: seen.append((g["grant_id"], state))]
    try:
        assert _verify(c, token, _init(h), tid).status_code == 200
        r = _verify(c, token, _init(h), tid, action="hand_back", state="page now: X, human check gone: yes")
        assert r.status_code == 200 and r.json()["closed"] is True
        assert _verify(c, token, _init(h), tid, action="hand_back").status_code == 403
        assert _verify(c, token, _init(h), tid, action="open").status_code == 403
        assert _verify(c, token, _init(h), tid, action="check").status_code == 403
    finally:
        BA.HAND_BACK_HOOKS[:] = saved
    assert seen == [(gid, "page now: X, human check gone: yes")]  # the hook ran exactly once
    g = h.db.one("SELECT outcome, closed_at FROM browser_grant WHERE grant_id=?", (gid,))
    assert g["outcome"] == "handed_back" and g["closed_at"]


def test_extend_once_and_watch_refuses_extend_and_hand_back(h):
    c = _client(h)
    tid = _task(h)
    _gid, token = _grant(h, tid, ask_id=_ask(h, tid))
    e0 = _verify(c, token, _init(h), tid).json()["expires_at"]
    e1 = _verify(c, token, _init(h), tid, action="extend").json()["expires_at"]
    assert abs(e1 - e0 - 15 * 60) < 2
    assert _verify(c, token, _init(h), tid, action="extend").status_code == 403
    sid = _session(h, tid)
    _w, wtok = _grant(h, tid, mode="watch", session_id=sid)
    assert _verify(c, wtok, _init(h), tid).json()["mode"] == "watch"
    assert _verify(c, wtok, _init(h), tid, action="extend").status_code == 403
    assert _verify(c, wtok, _init(h), tid, action="hand_back").status_code == 403
    assert _reasons(h)[-3:] == [
        "already extended once",
        "watch mode: extend refused",
        "watch mode: hand_back refused",
    ]


def test_watch_grant_dies_with_the_browser_and_check_needs_open(h):
    c = _client(h)
    tid = _task(h)
    sid = _session(h, tid)
    _w, wtok = _grant(h, tid, mode="watch", session_id=sid)
    assert _verify(c, wtok, _init(h), tid, action="check").status_code == 403  # never opened
    assert _verify(c, wtok, _init(h), tid).status_code == 200
    assert _verify(c, wtok, _init(h, user_id=AUTH), tid, action="check").status_code == 200
    with h.db.tx() as cx:
        cx.execute("UPDATE browser_session SET closed_at=? WHERE session_id=?", (h.db.now(), sid))
    assert _verify(c, wtok, _init(h), tid, action="check").status_code == 403
    assert _reasons(h)[-1] == "browser closed"


# ---- POST /v1/browser/grant and the [Watch] card (design 7.5) --------------------------------------


class FakeCards:
    tailnet_host = "mini.example.ts.net"

    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def post_watch(self, chat_id, thread, agent_id, site, url):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append((chat_id, thread, agent_id, site, url))
        return 4242


def _grant_req(c, tid, sid, **kw):
    body = {
        "mode": "watch",
        "person": PERSON,
        "scope": SCOPE,
        "caller": "shelly",
        "task_id": tid,
        "site": "example.com",
        "session_id": sid,
        "https_port": 8443,
    }
    return c.post("/v1/browser/grant", json={**body, **kw})


def test_watch_grant_posts_the_card_with_a_one_time_url(h):
    c = _client(h)
    cards = FakeCards()
    c.app.state.browser_cards = cards
    tid = _task(h)
    sid = _session(h, tid)
    r = _grant_req(c, tid, sid)
    assert r.status_code == 200 and r.json()["card"] is True, r.text
    assert "token" not in r.json()  # the raw token is never returned
    chat, thread, agent, site, url = cards.sent[0]
    assert (chat, thread, agent, site) == (AUTH, 7, "mini-worker", "example.com")
    assert url.startswith("https://mini.example.ts.net:8443/browser/t/")
    token = url.rsplit("/", 1)[1]
    g = h.db.one("SELECT * FROM browser_grant WHERE grant_id=?", (r.json()["grant_id"],))
    assert g["mode"] == "watch" and g["message_id"] == 4242 and g["session_id"] == sid
    assert g["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in "\n".join(h.db.conn.iterdump())
    # one card per browser
    assert _grant_req(c, tid, sid).json()["card"] is False
    # the URL works once opened by him
    assert _verify(c, token, _init(h), tid).json()["mode"] == "watch"


def test_watch_grant_skips(h, monkeypatch):
    from agent_harbor.awareness import settings as aw_settings

    c = _client(h)
    c.app.state.browser_cards = FakeCards()
    tid = _task(h)
    real = aw_settings.effective
    monkeypatch.setattr(
        aw_settings,
        "effective",
        lambda db, p, s, k: False if k == "browser.watch_card" else real(db, p, s, k),
    )
    assert _grant_req(c, tid, None).json() == {"ok": True, "card": False, "why": "browser.watch_card is off"}
    monkeypatch.setattr(aw_settings, "effective", real)
    group = _task(h, chat_id=-100123)
    assert _grant_req(c, group, None).json()["why"] == "task did not come from a private chat"
    assert (
        _grant_req(c, tid, None, https_port=None, person="other").json()["why"] == "viewer port not recorded"
    )
    assert _grant_req(c, tid, None, site="https://x.com/a").status_code == 422
    assert _grant_req(c, 99999, None).status_code == 404  # not this worker's task
    assert h.db.one("SELECT COUNT(*) FROM browser_grant")[0] == 0


def test_watch_grant_closed_when_the_card_fails(h):
    c = _client(h)
    c.app.state.browser_cards = FakeCards(fail=True)
    tid = _task(h)
    r = _grant_req(c, tid, _session(h, tid))
    assert r.json()["ok"] is False
    assert h.db.one("SELECT outcome FROM browser_grant")[0] == "refused"


async def test_watch_card_edited_to_closed_when_the_browser_closes(h):
    from agent_harbor.gateway.browser_cards import BrowserCards

    class Bot:
        def __init__(self):
            self.edits = []

        async def edit_message_text(self, **kw):
            self.edits.append(kw)

    gw = SimpleNamespace(db=h.db, bot=Bot())
    cards = BrowserCards(gw, tailnet_host="m.ts.net")
    tid = _task(h)
    sid = _session(h, tid)
    gid, _ = _grant(h, tid, mode="watch", session_id=sid)
    with h.db.tx() as cx:
        cx.execute("UPDATE browser_grant SET message_id=55 WHERE grant_id=?", (gid,))
    assert await cards.close_finished() == 0  # browser still open
    with h.db.tx() as cx:
        cx.execute("UPDATE browser_session SET closed_at=? WHERE session_id=?", (h.db.now(), sid))
    assert await cards.close_finished() == 1
    e = gw.bot.edits[0]
    assert (
        e["chat_id"] == AUTH and e["message_id"] == 55 and "closed" in e["text"] and e["reply_markup"] is None
    )
    assert h.db.one("SELECT outcome FROM browser_grant WHERE grant_id=?", (gid,))[0] == "closed"
    assert await cards.close_finished() == 0  # once


async def test_watch_card_markup_is_a_quiet_web_app_button():
    from agent_harbor.gateway.browser_cards import BrowserCards

    class Bot:
        async def send_message(self, **kw):
            self.kw = kw
            return SimpleNamespace(message_id=9)

    gw = SimpleNamespace(db=None, bot=Bot())
    mid = await BrowserCards(gw, "m.ts.net").post_watch(
        AUTH, 3, "mini-worker", "example.com", "https://m/browser/t/x"
    )
    kw = gw.bot.kw
    assert mid == 9 and kw["disable_notification"] is True and kw["message_thread_id"] == 3
    btn = kw["reply_markup"].inline_keyboard[0][0]
    assert btn.text == "Watch" and btn.web_app.url == "https://m/browser/t/x"
    assert "is browsing example.com" in kw["text"]


# ---- the viewer (fakes; socketpair only) -------------------------------------------------------------


class FakeAudit:
    def __init__(self):
        self.events = []

    def event(self, operation, result="ok", **meta):
        self.events.append((operation, result, meta))


class FakeHost:
    def __init__(self, tmp, deadline=None):
        now = time.time()
        self.spec = SimpleNamespace(
            person=PERSON,
            scope=SCOPE,
            task_id=1,
            caller="shelly",
            throwaway=False,
            home=str(tmp),
            deadline=deadline or now + 3600,
        )
        self.closed = None
        self.audit = FakeAudit()
        self.memory_hooks = []
        self.ports = {"https": 8443, "backend": 8747}
        self.session_id = 3
        self.last_op = 0.0
        self.clock = time.time
        self.driver = SimpleNamespace(page=None)

    def submit(self, fn):
        f = Future()
        try:
            f.set_result(fn())
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f


class FakeOps:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name in ("tap", "drag", "scroll", "text", "key", "back", "reload"):
            return lambda *a: self.calls.append((name, a))
        raise AttributeError(name)

    def capture(self):
        return b"\xff\xd8jpeg"

    def state(self):
        return {"url": "https://example.com/", "title": "Example"}

    def human_state(self):
        return "page now: Example, human check gone: yes"

    def run(self, fn, timeout_s=5):
        return fn()


class FakeClient:
    def __init__(self, mode="takeover", expires_in=900):
        self.mode, self.expires_in, self.calls = mode, expires_in, []
        self.refuse: set[str] = set()

    def verify(self, body):
        self.calls.append(body)
        if body["action"] in self.refuse:
            return {"ok": False, "reason": "no"}
        return {
            "ok": True,
            "grant_id": 5,
            "mode": self.mode,
            "site": "example.com",
            "expires_at": time.time() + self.expires_in,
            "user_id": AUTH,
        }

    def grant(self, body):
        self.calls.append(body)
        return {"ok": True, "card": True}


HDR = {"tailscale-user-login": "s@x", "host": "mini.ts.net:8443"}
TOKEN = "T" * 43


def _viewer(tmp_path, mode="takeover", **kw):
    host = FakeHost(tmp_path)
    client = FakeClient(mode, **kw)
    ops = FakeOps()
    return V.Viewer(host, None, client=client, ops=ops, login_env={}), host, client, ops


def _open(v):
    r = v.handle_http(
        "POST", "/browser/api/session", HDR, json.dumps({"token": TOKEN, "init_data": "i"}).encode()
    )
    assert r.status == 200, r.body
    return json.loads(r.body)


def _act(v, secret, action):
    body = json.dumps({"secret": secret, "init_data": "i", "action": action}).encode()
    return v.handle_http("POST", "/browser/api/action", HDR, body)


def test_viewer_page_has_strict_csp_and_no_url_bar(tmp_path):
    v, *_ = _viewer(tmp_path)
    r = v.handle_http("GET", f"/browser/t/{TOKEN}", HDR, b"")
    assert r.status == 200
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "script-src 'self' https://telegram.org" in csp
    assert "unsafe-inline" not in csp and "wss://mini.ts.net:8443" in csp
    html = r.body.decode()
    assert 'type="url"' not in html and "<script>" not in html and "style=" not in html
    assert v.handle_http("GET", "/browser/t/short", HDR, b"").status == 404
    assert v.handle_http("GET", "/browser/static/../viewer.py", HDR, b"").status == 404
    assert v.handle_http("GET", "/browser/static/viewer.js", HDR, b"").status == 200


def test_viewer_refuses_without_tailnet_login_or_with_the_wrong_one(tmp_path):
    v, _host, client, _ = _viewer(tmp_path)
    body = json.dumps({"token": TOKEN, "init_data": "i"}).encode()
    assert v.handle_http("POST", "/browser/api/session", {"host": "x"}, body).status == 403
    v.expected_login = "him@example.com"
    assert v.handle_http("POST", "/browser/api/session", HDR, body).status == 403
    assert client.calls == []  # refused before the coordinator is asked


def test_viewer_open_forwards_identity_and_init_data(tmp_path):
    v, _host, client, _ = _viewer(tmp_path)
    d = _open(v)
    assert d["mode"] == "takeover" and d["can_extend"] is True and "secret" in d
    call = client.calls[0]
    assert call == {
        "person": PERSON,
        "scope": SCOPE,
        "task_id": 1,
        "token": TOKEN,
        "init_data": "i",
        "action": "open",
        "tailnet_login": "s@x",
    }
    client.refuse.add("open")
    r = v.handle_http(
        "POST", "/browser/api/session", HDR, json.dumps({"token": TOKEN, "init_data": "j"}).encode()
    )
    assert r.status == 403


def test_watch_mode_refuses_input_on_the_server(tmp_path):
    v, host, client, ops = _viewer(tmp_path, mode="watch")
    d = _open(v)
    assert d["mode"] == "watch" and d["can_extend"] is False
    s = v._find(d["secret"])
    for msg in (
        {"type": "tap", "x": 0.5, "y": 0.5},
        {"type": "drag", "x0": 0, "y0": 0, "x1": 1, "y1": 1},
        {"type": "scroll", "dy": 300},
        {"type": "text", "text": "secret words"},
        {"type": "key", "key": "Enter"},
        {"type": "hand_back"},
        {"type": "extend"},
    ):
        v.ws_message(s, msg)
    n_calls = len(client.calls)
    for action in ("back", "reload", "hand_back", "extend"):
        assert _act(v, d["secret"], action).status == 403
    assert ops.calls == []  # nothing reached the page
    assert len(client.calls) == n_calls  # hand back / extend never even reached the coordinator
    refused = [m for op, res, m in host.audit.events if op == "browser.viewer" and res == "refused"]
    assert [m["what"] for m in refused] == [
        "tap",
        "drag",
        "scroll",
        "text",
        "key",
        "hand_back",
        "extend",
        "back",
        "reload",
        "hand_back",
        "extend",
    ]
    assert all(m["reason"] == "watch mode" for m in refused)
    assert "secret words" not in json.dumps(host.audit.events)  # typed text is never audited


def test_takeover_input_reaches_the_page(tmp_path):
    v, host, _client, ops = _viewer(tmp_path)
    s = v._find(_open(v)["secret"])
    v.ws_message(s, {"type": "tap", "x": 2, "y": -1})  # clamped to the frame
    v.ws_message(s, {"type": "text", "text": "x" * 5000})
    v.ws_message(s, {"type": "key", "key": "Enter"})
    v.ws_message(s, {"type": "key", "key": "F12"})  # not on the list: ignored
    v.ws_message(s, {"type": "scroll", "dy": 99999})
    v.ws_message(s, {"type": "navigate", "url": "https://evil.example"})  # no URL bar: ignored
    assert ops.calls[0] == ("tap", (1.0, 0.0))
    assert ops.calls[1][0] == "text" and len(ops.calls[1][1][0]) == V.TEXT_MAX
    assert ops.calls[2] == ("key", ("Enter",))
    assert ops.calls[3][0] == "scroll" and ops.calls[3][1][0] == V.SCROLL_MAX
    assert len(ops.calls) == 4
    assert host.last_op > 0  # his input keeps the host from idling out


def test_takeover_actions_reverify_and_hand_back_closes(tmp_path):
    v, _host, client, ops = _viewer(tmp_path)
    secret = _open(v)["secret"]
    assert _act(v, secret, "back").status == 200 and ops.calls == [("back", ())]
    assert client.calls[-1]["action"] == "check"
    r = _act(v, secret, "extend")
    assert r.status == 200 and json.loads(r.body)["can_extend"] is False
    r = _act(v, secret, "hand_back")
    assert r.status == 200 and json.loads(r.body)["closed"] is True
    assert client.calls[-1]["action"] == "hand_back"
    assert client.calls[-1]["state"] == "page now: Example, human check gone: yes"
    assert _act(v, secret, "back").status == 403  # the session is gone
    assert _act(v, "nope", "back").status == 403


def test_viewer_token_reuse_after_hand_back_refused_end_to_end(h, tmp_path):
    """The viewer against the real coordinator endpoints (TestClient), not a fake client."""
    c = _client(h)
    tid = _task(h)
    _gid, token = _grant(h, tid, ask_id=_ask(h, tid))

    class Bridge:
        def verify(self, body):
            r = c.post("/v1/browser/verify", json=body)
            return r.json()

    host = FakeHost(tmp_path)
    host.spec.task_id = tid
    host.spec.deadline = h.db.clock().timestamp() + 3600  # the harness clock, not the wall clock
    v = V.Viewer(
        host, None, client=Bridge(), ops=FakeOps(), login_env={}, clock=lambda: h.db.clock().timestamp()
    )
    init = _init(h)
    r = v.handle_http(
        "POST", "/browser/api/session", HDR, json.dumps({"token": token, "init_data": init}).encode()
    )
    assert r.status == 200, r.body
    secret = json.loads(r.body)["secret"]
    body = json.dumps({"secret": secret, "init_data": init, "action": "hand_back"}).encode()
    assert v.handle_http("POST", "/browser/api/action", HDR, body).status == 200
    again = v.handle_http(
        "POST", "/browser/api/session", HDR, json.dumps({"token": token, "init_data": init}).encode()
    )
    assert again.status == 403
    assert "grant closed (handed_back)" in _reasons(h)


def test_session_expiry_from_the_coordinator_is_capped_by_the_host_deadline(tmp_path):
    v, host, _c, _o = _viewer(tmp_path, expires_in=900)
    host.spec.deadline = time.time() + 60
    s = v._find(_open(v)["secret"])
    assert s.expires <= host.spec.deadline


# -- websocket over a socketpair --


def _client_frame(op: int, payload: bytes) -> bytes:
    mask = os.urandom(4)
    n = len(payload)
    head = bytes([0x80 | op])
    head += bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack("!H", n)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _read_frames(sock, until_close=True, timeout=5.0):
    """Frames until a close frame (until_close) or until `timeout` seconds have passed."""
    end = time.monotonic() + timeout
    frames = []
    buf = b""
    while time.monotonic() < end:
        sock.settimeout(max(0.05, end - time.monotonic()))
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            break
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 2:
            n = buf[1] & 0x7F
            off = 2
            if n == 126:
                if len(buf) < 4:
                    break
                n = struct.unpack("!H", buf[2:4])[0]
                off = 4
            if len(buf) < off + n:
                break
            frames.append((buf[0] & 0x0F, buf[off : off + n]))
            buf = buf[off + n :]
            if frames[-1][0] == 0x8 and until_close:
                return frames
    return frames


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


def test_session_expiry_closes_the_socket(tmp_path):
    clock = Clock()
    v, _host, _client, _ops = _viewer(tmp_path, expires_in=900)
    v.clock = clock
    secret = _open(v)["secret"]
    srv, cli = socket.socketpair()
    t = threading.Thread(target=v.serve_ws, args=(srv, HDR), daemon=True)
    t.start()
    cli.sendall(_client_frame(0x1, json.dumps({"type": "auth", "secret": secret, "init_data": "i"}).encode()))
    first = _read_frames(cli, until_close=False, timeout=1.0)
    assert any(op == 0x2 for op, _ in first)  # JPEG frames arrive
    ready = [json.loads(p) for op, p in first if op == 0x1]
    assert ready[0]["type"] == "ready" and ready[0]["mode"] == "takeover"
    clock.t += 16 * 60  # past the 15 minutes
    rest = _read_frames(cli, timeout=5.0)
    closes = [p for op, p in rest if op == 0x8]
    assert closes and struct.unpack("!H", closes[0][:2])[0] == V.CLOSE_EXPIRED
    t.join(5)
    assert not t.is_alive()
    assert v._find(secret) is None  # the session is gone too
    cli.close()


def test_ws_without_auth_or_with_bad_secret_is_closed(tmp_path):
    v, *_ = _viewer(tmp_path)
    _open(v)
    srv, cli = socket.socketpair()
    t = threading.Thread(target=v.serve_ws, args=(srv, HDR), daemon=True)
    t.start()
    cli.sendall(
        _client_frame(0x1, json.dumps({"type": "auth", "secret": "wrong", "init_data": "i"}).encode())
    )
    frames = _read_frames(cli)
    assert frames[-1][0] == 0x8 and struct.unpack("!H", frames[-1][1][:2])[0] == V.CLOSE_REFUSED
    assert not any(op == 0x2 for op, _ in frames)  # no frame before auth
    t.join(5)
    cli.close()


def test_memory_shed_stops_frames_and_attach_registers_the_hook(tmp_path, monkeypatch):
    host = FakeHost(tmp_path)
    started = []
    monkeypatch.setattr(
        V.threading, "Thread", lambda target, **kw: SimpleNamespace(start=lambda: started.append(target))
    )
    v = V.attach(host, None)
    assert host.memory_hooks == [v.shed] and len(started) == 2
    host.memory_hooks[0]()
    assert v.paused is True


def test_page_ops_scale_input_and_decode_frames(tmp_path):
    sent = []

    class CDP:
        def send(self, method, params=None):
            sent.append((method, params))
            if method == "Page.captureScreenshot":
                import base64

                return {"data": base64.b64encode(b"jpeg!").decode()}
            return {}

    page = SimpleNamespace(
        viewport_size={"width": 1280, "height": 800}, url="https://example.com/a?q=1", title=lambda: "T"
    )
    page.context = SimpleNamespace(new_cdp_session=lambda p: CDP())
    host = FakeHost(tmp_path)
    host.driver.page = page
    ops = V.PageOps(host, wake=lambda: None)
    assert ops.capture() == b"jpeg!"
    assert sent[0] == ("Page.captureScreenshot", {"format": "jpeg", "quality": 60, "fromSurface": True})
    ops.tap(0.5, 0.25)
    pressed = [p for m, p in sent if m == "Input.dispatchMouseEvent" and p["type"] == "mousePressed"]
    assert pressed[0]["x"] == 640 and pressed[0]["y"] == 200
    ops.text("hola")
    assert sent[-1] == ("Input.insertText", {"text": "hola"})
    assert ops.state() == {"url": "https://example.com/a", "title": "T"}  # no query string shown


def test_watch_card_request_waits_for_a_site(tmp_path):
    host = FakeHost(tmp_path)
    host.driver.page = SimpleNamespace(url="https://www.example.com/path?x=1")
    client = FakeClient()
    v = V.Viewer(host, None, client=client, ops=V.PageOps(host, wake=lambda: None), login_env={})
    v.request_watch_card(poll_s=0.01, give_up_s=1)
    g = client.calls[0]
    assert g["mode"] == "watch" and g["site"] == "www.example.com" and g["https_port"] == 8443
    assert (g["person"], g["scope"], g["task_id"], g["session_id"]) == (PERSON, SCOPE, 1, 3)
    host.spec.throwaway = True  # the unsubscribe fallback's throwaway browser gets no card
    client.calls.clear()
    v.request_watch_card(poll_s=0.01, give_up_s=1)
    assert client.calls == []


def test_viewer_never_binds_a_port(tmp_path, monkeypatch):
    """attach serves only the socket B1 hands over; nothing in the module binds."""
    import inspect

    code = inspect.getsource(V).split('"""', 2)[2]  # without the module docstring
    assert ".bind(" not in code and ".listen(" not in code
    assert "tailscale serve" not in code.lower() and "subprocess" not in code  # never configures serve


# ---- review r1 (0117 fix pass) ---------------------------------------------------------------------


def test_r1_sf11_check_and_hand_back_after_the_extension_accept_the_opening_initdata(h):
    c = _client(h)
    tid = _task(h)
    _gid, token = _grant(h, tid, ask_id=_ask(h, tid), life_s=3600)
    first = _init(h)
    assert _verify(c, token, first, tid).status_code == 200  # opened
    h.clock.advance(14 * 60)
    assert _verify(c, token, _init(h), tid, action="extend").status_code == 200  # +15 min
    h.clock.advance(6 * 60)  # minute 20: the opening initData is 20 min old
    assert _verify(c, token, first, tid, action="extend").status_code == 403  # extend: fresh only
    # initData from long before this grant was opened is still stale
    assert _verify(c, token, _init(h, age_s=40 * 60), tid, action="check").status_code == 403
    assert _reasons(h)[-1] == "stale initData"
    assert _verify(c, token, first, tid, action="check").status_code == 200
    assert _verify(c, token, first, tid, action="hand_back").status_code == 200


def test_r1_sf10_a_live_socket_closes_when_the_grant_closes(tmp_path):
    clock = Clock()
    v, _host, client, _ops = _viewer(tmp_path, expires_in=900)
    v.clock = clock
    secret = _open(v)["secret"]
    srv, cli = socket.socketpair()
    t = threading.Thread(target=v.serve_ws, args=(srv, HDR), daemon=True)
    t.start()
    cli.sendall(_client_frame(0x1, json.dumps({"type": "auth", "secret": secret, "init_data": "i"}).encode()))
    first = _read_frames(cli, until_close=False, timeout=1.0)
    assert any(op == 0x2 for op, _ in first)
    client.refuse = {"check"}  # he tapped Skip: the grant is closed on the coordinator
    clock.t += V.RECHECK_S + 1
    rest = _read_frames(cli, timeout=5.0)
    closes = [p for op, p in rest if op == 0x8]
    assert closes and struct.unpack("!H", closes[0][:2])[0] == V.CLOSE_REFUSED
    t.join(5)
    assert not t.is_alive()
    assert any(b["action"] == "check" and b["init_data"] == "i" for b in client.calls[-1:])
    cli.close()
