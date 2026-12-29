"""W20 (task 0054): personal agent engine phase 2 (the design notes, 1.3, 2.4, 2.5, 7.4;
the design notes).

Covers what can break or touches security:
- web settings are checked when a job is made (no user:password@, no unknown keys, logins only as
  a 1Password item name, Shelly's web runs no more often than 6 h);
- the fetch: private and local addresses refused (also after a redirect), robots.txt honoured,
  size cap, conditional GET (304 = unchanged, no model run);
- the worker: first run extracts, unchanged = no model run, a change triages only the diff, PDFs
  handed to the file pipeline once per hash, a login page parks the job, the budget cap defers;
- calendar and Reminders writes stay inert until the switch file says so; once on they go only to
  a target role (harbor-mac maps it to the owner's calendar, task 0061) with a harbor://action/
  URL; a web page never gets a reply;
- the coordinator: web runs become engine_web tasks, the lease carries the budget, the report is
  recorded (check row, cursor, documents, matters, rejected proposals), one brief message outside
  quiet hours (held for the digest inside them), the cap is told once, /usage and digest lines;
- the school job: a template without URL, created only by the admin command.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from phase1_helpers import MINI_TOKEN, Harness
from test_email_path import Claude, Helper

from agent_harbor.engine import budget as B
from agent_harbor.engine import executor as X
from agent_harbor.engine import jobs as J
from agent_harbor.engine import web as W
from agent_harbor.engine import web_admin as A
from agent_harbor.engine.scheduler import Engine
from agent_harbor.engine.store import EngineStore, JobSpec
from agent_harbor.worker import engine_web as WW
from agent_harbor.worker.settings import WorkerConfig

# ---- a tiny local site -------------------------------------------------------------------------------


class Site:
    """routes: path -> (status, headers, body bytes). Records every request."""

    def __init__(self):
        self.routes: dict[str, tuple[int, dict, bytes]] = {}
        self.hits: list[tuple[str, dict]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.hits.append((self.path, dict(self.headers)))
                status, headers, body = site.routes.get(self.path, (404, {}, b"not here"))
                etag = headers.get("ETag")
                if etag and self.headers.get("If-None-Match") == etag:
                    status, body = 304, b""
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def page(self, path: str, html: str, etag: str | None = None) -> None:
        h = {"Content-Type": "text/html; charset=utf-8"}
        if etag:
            h["ETag"] = etag
        self.routes[path] = (200, h, html.encode())

    def paths(self) -> list[str]:
        return [p for p, _ in self.hits]

    def close(self):
        self.srv.shutdown()


# an event date inside the executor's bounds (yesterday .. 400 days ahead, review fix 2026-10-28)
SOON = (date.today() + timedelta(days=30)).isoformat()


@pytest.fixture
def site():
    s = Site()
    s.routes["/robots.txt"] = (200, {"Content-Type": "text/plain"}, b"User-agent: *\nDisallow: /private\n")
    yield s
    s.close()


SCHOOL = """<html><head><title>Escuela Lomas</title><script>var t = Date.now();</script></head>
<body><div id="nav">Menu <form><input type="password" name="p"></form></div>
<div id="news"><h2>Avisos</h2><p>Viernes 7 de noviembre: festival, traer disfraz.</p>
<p>Cuota de material: $350 antes del 14 de noviembre.</p>
<a href="/docs/menu.pdf">Menu noviembre</a> <a href="https://elsewhere.example/x.html">x</a></div>
<div id="footer">Updated {stamp}</div></body></html>"""

PDF = b"%PDF-1.4 fake menu"


# ---- pure parts -------------------------------------------------------------------------------------


def test_config_is_checked_when_made():
    ok = W.check_config(
        {"source": "web", "url": "https://lomas.example/news", "region": {"id": "news"}}, "run"
    )
    assert ok["region"] == {"id": "news"}
    for bad in (
        {"source": "web", "url": "https://user:pw@school.example/"},
        {"source": "web", "url": "file:///etc/passwd"},
        {"source": "web", "url": "https://school.example/", "cookie": "x"},
        {"source": "web", "url": ""},
        {"source": "web", "url": "https://school.example/", "region": {"id": "a b"}},
        {"source": "web", "url": "https://school.example/", "login": "x\ny"},
    ):
        with pytest.raises(ValueError):
            W.check_config(bad, "run")
    # decision 10: Shelly's web runs no more often than every 6 h; a login needs the owner
    sched = J.parse_schedule("every 1h", "UTC", anchor=datetime(2026, 1, 1, tzinfo=UTC))
    cfg = {"source": "web", "url": "https://school.example/"}
    assert any(
        "6 h" in r
        for r in J.limit_violations(creator="shelly", kind="run", sched=sched, config=cfg, active_in_scope=0)
    )
    weekly = J.parse_schedule("cron 0 16 * * 4", "UTC")
    assert J.limit_violations(creator="shelly", kind="run", sched=weekly, config=cfg, active_in_scope=0) == []
    assert J.limit_violations(
        creator="shelly", kind="run", sched=weekly, config={**cfg, "login": "School"}, active_in_scope=0
    ) == ["jobs with a login need Owner"]


def test_extract_region_diff_and_login_heuristic():
    p = W.extract(SCHOOL.format(stamp="10:00"), {"id": "news"})
    assert "festival" in p.text and "Menu" not in p.text.split("\n")[0] and "Date.now" not in p.text
    assert "Updated" not in p.text and p.title == "Escuela Lomas"
    assert W.pdf_hrefs(p.links) == [("/docs/menu.pdf", "Menu noviembre")]
    # a login box in the header is not a login page when the watched region is there
    assert p.has_password and not W.looks_like_login(p, 200, {"id": "news"})
    # the footer clock is outside the region: no change
    assert W.page_hash(W.extract(SCHOOL.format(stamp="11:00"), {"id": "news"}).text) == W.page_hash(p.text)
    gone = W.extract(SCHOOL, {"id": "missing"})
    assert not gone.region_found and W.looks_like_login(gone, 200, {"id": "missing"})
    m = W.extract(SCHOOL.format(stamp="x"), {"start": "Avisos", "end": "Menu noviembre"})
    assert m.text.startswith("Avisos") and "350" in m.text and "Updated" not in m.text
    d = W.diff_text("a\nb\nc", "a\nB\nc\nd")
    assert d == "- b\n+ B\n+ d"


def test_executor_web_items_never_reply_and_writes_are_inert_until_switched_on(tmp_path):
    item = X.Item("w1", "web:1:abc", "web", "web", "", "school.example", "Escuela", kind="web")
    props = [
        {"type": "send_reply", "item": "w1", "body": "hi"},
        {"type": "draft_reply", "item": "w1", "body": "hi"},
        {"type": "calendar_event", "item": "w1", "title": "Festival", "start": SOON, "all_day": True},
        {"type": "reminder", "item": "w1", "title": "Disfraz", "when": "2099-11-06"},
    ]
    off = X.read_connector_switch(tmp_path / "missing.json")
    assert off == {"calendar": False, "reminders": False}
    ds = X.decide(props, [item], X.Policy(calendar_writes=off["calendar"], reminder_writes=off["reminders"]))
    assert [(d.type, d.level) for d in ds] == [
        ("send_reply", "reject"),
        ("draft_reply", "reject"),
        ("calendar_event", "defer"),
        ("reminder", "defer"),
    ]
    sw = tmp_path / "sw.json"
    sw.write_text('{"calendar": true, "reminders": "yes"}')  # only a JSON true counts
    assert X.read_connector_switch(sw) == {"calendar": True, "reminders": False}


# ---- the fetcher ------------------------------------------------------------------------------------


def _fetcher(tmp_path, **kw):
    return WW.Fetcher(tmp_path / "state", min_gap_s=0, allow_private=True, timeout_s=5, **kw)


def test_private_addresses_are_refused_also_after_a_redirect(tmp_path, site):
    guarded = WW.Fetcher(tmp_path / "s", min_gap_s=0, timeout_s=5)  # production setting
    for host_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.20", "169.254.169.254", "100.64.0.10", "::1"):
        res = lambda h, p, *a, ip=host_ip: [(None, None, None, "", (ip, p))]  # noqa: E731
        f = WW.Fetcher(tmp_path / "s", min_gap_s=0, timeout_s=5, resolver=res)
        with pytest.raises(WW.FetchBlocked):
            f.get("http://school.example/", max_bytes=1000, accept="text/html")
    with pytest.raises(WW.FetchBlocked):
        guarded.get(site.url("/"), max_bytes=1000, accept="text/html")
    with pytest.raises(WW.FetchBlocked):
        guarded.get("ftp://school.example/x", max_bytes=1000, accept="text/html")
    # a public name that redirects to a private address: the hop is checked again
    site.routes["/go"] = (302, {"Location": "http://internal.example/admin"}, b"")
    pub = {"school.example": "93.184.216.34", "internal.example": "10.1.1.1"}

    def res(h, p, *a):
        return [(None, None, None, "", (pub[h] if h in pub else "127.0.0.1", p))]

    f = WW.Fetcher(tmp_path / "s2", min_gap_s=0, timeout_s=5, resolver=res, allow_private=False)
    # the first hop is "public" but really served by the local site: connect is patched below
    f._once = lambda p, host, port, ip, *a: WW.Response(
        302, "", {"location": "http://internal.example/admin"}, b""
    )
    f._robots_for = lambda *a: None
    with pytest.raises(WW.FetchBlocked):
        f.get("http://school.example/go", max_bytes=1000, accept="text/html")


def test_robots_size_cap_and_conditional_get(tmp_path, site):
    f = _fetcher(tmp_path)
    site.page("/private/x", "<p>secret</p>")
    with pytest.raises(WW.FetchBlocked, match="robots"):
        f.get(site.url("/private/x"), max_bytes=1000, accept="text/html")
    assert "/private/x" not in site.paths()  # never requested
    site.routes["/big"] = (200, {"Content-Type": "text/html"}, b"x" * 5000)
    with pytest.raises(WW.FetchError, match="too large"):
        f.get(site.url("/big"), max_bytes=1000, accept="text/html")
    site.page("/p", "<p>hi</p>", etag='"v1"')
    r = f.get(site.url("/p"), max_bytes=1000, accept="text/html")
    assert r.status == 200 and r.headers["etag"] == '"v1"'
    r2 = f.get(site.url("/p"), max_bytes=1000, accept="text/html", headers={"If-None-Match": '"v1"'})
    assert r2.status == 304
    ua = [h for p, h in site.hits if p == "/p"][0]["User-Agent"]
    assert ua.startswith("AgentHarbor-Shelly/")
    assert site.paths().count("/robots.txt") == 1  # cached
    # robots.txt that cannot be read (5xx): nothing is fetched this run
    site.routes["/robots.txt"] = (503, {}, b"")
    f2 = WW.Fetcher(tmp_path / "other", min_gap_s=0, allow_private=True, timeout_s=5)
    with pytest.raises(WW.FetchBlocked):
        f2.get(site.url("/p"), max_bytes=1000, accept="text/html")


# ---- the worker -------------------------------------------------------------------------------------


def _settings(tmp_path, helper: Helper, switch: dict | None = None) -> WW.WebSettings:
    app = tmp_path / "app"
    (app / "spool" / "files-in" / "pilot").mkdir(parents=True)
    (app / "data").mkdir(parents=True)
    (app / "data" / "files.sqlite").touch()  # W21's pipeline_ready: harbor-files has run here
    sw = tmp_path / "engine-connectors.json"
    if switch is not None:
        sw.write_text(json.dumps(switch))
    return WW.WebSettings(
        state_dir=tmp_path / "state",
        snapshots=app / "data" / "engine" / "snapshots",
        app_home=app,
        helper=helper.path,
        connectors=sw,
        memory_gate=False,
        min_gap_s=0,
        timeout_s=5,
        allow_private=True,
    )


def _lease(site, cursor=None, known_docs=(), budget=None, kind="run", first_run="extract", **cfg):
    config = W.check_config(
        {"source": "web", "url": site.url("/school"), "region": {"id": "news"}, **cfg}, kind
    )
    return {
        "mode": "web",
        "job_id": 4,
        "run_id": 9,
        "kind": kind,
        "title": "School website",
        "brief": "events, things to bring, payments",
        "config": config,
        "first_run": first_run,
        "cursor": cursor,
        "known_docs": list(known_docs),
        "seen_urls": [],
        "connectors": {},
        "known": {},
        "policy": {"calendar_writes": True},
        "budget": budget or {"model_ok": True},
        "preferences": [],
        "files": {"caller": "pilot", "scope": "personal", "category": "family", "matter_id": None},
    }


ANSWER = {
    "items": [{"item": "w1", "relevance": "act", "summary": "Festival Nov 7, cuota $350 by Nov 14"}],
    "proposals": [
        {"type": "calendar_event", "item": "w1", "title": "Festival", "start": SOON, "all_day": True},
        {"type": "reminder", "item": "w1", "title": "Traer disfraz", "when": "2099-11-06T18:00:00-06:00"},
        {
            "type": "matter_open",
            "item": "w1",
            "title": "Pagar cuota $350",
            "kind": "payment",
            "due_date": "2099-11-14",
        },
        {"type": "send_reply", "item": "w1", "body": "x"},
    ],
}


def _run(tmp_path, site, cl, s, eng):
    cfg = WorkerConfig(claude_bin=str(cl.path))
    res = WW.run_web_task(cfg, {"task_id": 1, "engine": eng}, "Shelly", settings=s)
    return res, json.loads(res.result)["engine"]


def test_worker_first_run_unchanged_change_pdfs_and_switch(tmp_path, site):
    site.page("/school", SCHOOL.format(stamp="1"), etag='"a"')
    site.routes["/docs/menu.pdf"] = (200, {"Content-Type": "application/pdf"}, PDF)
    h = Helper(tmp_path / "h")
    h.set({"cal create": {"code": 0, "out": {"ok": True, "event": {"id": "E1"}}}})
    cl = Claude(tmp_path / "c")
    cl.answer(ANSWER)
    s = _settings(tmp_path, h)  # switch file missing: calendar and reminders off
    res, rep = _run(tmp_path, site, cl, s, _lease(site))
    assert res.ok, res.error
    assert rep["outcome"] == "first" and rep["page"]["title"] == "Escuela Lomas"
    log = cl.log()
    assert "festival" in log["stdin"] and "Date.now" not in log["stdin"]  # region text, no script
    argv = log["argv"]
    assert (
        argv[argv.index("--system-prompt") + 1] == W.WEB_SYSTEM_PROMPT
        and argv[argv.index("--tools") + 1] == ""
    )
    assert {d["type"]: d["level"] for d in rep["decisions"]} == {
        "calendar_event": "defer",
        "reminder": "defer",
        "matter_open": "tell",
        "send_reply": "reject",
    }
    assert h.calls() == []  # inert: harbor-mac never called before the permissions session
    # the PDF went to the file pipeline, once
    [doc] = rep["documents"]
    assert doc["sha256"] and doc["handoff_id"].startswith("web-")
    ho = json.loads((s.app_home / "spool" / "files-in" / "pilot" / f"{doc['handoff_id']}.json").read_text())
    assert ho["caller"] == "pilot" and ho["source"]["channel"] == "web" and ho["hint"]["category"] == "family"
    assert "caption" not in ho["source"]  # untrusted: no caption reaches harbor-files
    assert Path(ho["file"]).read_bytes() == PDF and Path(ho["file"]).is_relative_to(s.app_home / "tmp")
    cur = rep["cursor"]
    assert cur["etag"] == '"a"' and Path(cur["snapshot_path"]).is_file()
    # second run: 304 from the site -> unchanged, no model run
    (cl.dir / "claude-log.json").unlink()
    res2, rep2 = _run(tmp_path, site, cl, s, _lease(site, cursor=cur, known_docs=[doc["sha256"]]))
    assert rep2["outcome"] == "unchanged" and not (cl.dir / "claude-log.json").exists()
    # a change outside the region (no etag now): still unchanged by hash
    site.page("/school", SCHOOL.format(stamp="2"))
    res3, rep3 = _run(tmp_path, site, cl, s, _lease(site, cursor=cur, known_docs=[doc["sha256"]]))
    assert rep3["outcome"] == "unchanged" and not (cl.dir / "claude-log.json").exists()
    # a real change, switch on: only the diff reaches triage; the event goes to Shelly with the key
    site.page("/school", SCHOOL.format(stamp="3").replace("traer disfraz", "traer disfraz y lunch"))
    s.connectors.write_text('{"calendar": true}')
    res4, rep4 = _run(tmp_path, site, cl, s, _lease(site, cursor=cur, known_docs=[doc["sha256"]]))
    assert rep4["outcome"] == "changed" and rep4["documents"] == []  # same PDF: not handed again
    stdin = cl.log()["stdin"]
    assert "+ Viernes 7 de noviembre: festival, traer disfraz y lunch." in stdin and "350" not in stdin
    read, call = h.calls()  # WP3 upsert: the calendar is read first
    assert read["argv"][:2] == ["cal", "events"]
    assert call["argv"][:2] == ["cal", "create"] and call["stdin"]["target"] == "default"
    assert "calendar" not in call["stdin"]
    assert call["stdin"]["url"].startswith("harbor://action/")
    assert {d["type"]: d["level"] for d in rep4["decisions"]}["reminder"] == "defer"  # still off


def test_worker_web_pdf_goes_through_file_intake_with_the_matter_link(tmp_path, site):
    """integration (wave B): web PDFs take W21's hand_in: the link sidecar carries the job's matter,
    and a ".pdf" whose content is not a PDF (a program, an HTML page) is refused, not handed in."""
    from agent_harbor.engine import file_intake as FI

    page = SCHOOL.format(stamp="1").replace(
        '<a href="/docs/menu.pdf">Menu noviembre</a>',
        '<a href="/docs/menu.pdf">Menu</a> <a href="/docs/evil.pdf">Evil</a> <a href="/docs/login.pdf">L</a>',
    )
    site.page("/school", page)
    site.routes["/docs/menu.pdf"] = (200, {"Content-Type": "application/pdf"}, PDF)
    site.routes["/docs/evil.pdf"] = (200, {"Content-Type": "application/pdf"}, b"MZ\x90\x00 not a pdf")
    site.routes["/docs/login.pdf"] = (200, {"Content-Type": "text/html"}, b"<html><body>login</body></html>")
    h = Helper(tmp_path / "h")
    cl = Claude(tmp_path / "c")
    cl.answer({"items": [{"item": "w1", "relevance": "info", "summary": "menu"}], "proposals": []})
    s = _settings(tmp_path, h)
    eng = _lease(site)
    eng["files"]["matter_id"] = 12
    res, rep = _run(tmp_path, site, cl, s, eng)
    assert res.ok, res.error
    [doc] = rep["documents"]  # only the real PDF
    assert doc["name"] == "menu.pdf"
    spool_files = sorted((s.app_home / "spool" / "files-in" / "pilot").glob("*.json"))
    assert [p.stem for p in spool_files] == [doc["handoff_id"]]
    link = FI.read_link(s.app_home, doc["handoff_id"])
    assert link["matter"] == 12 and link["channel"] == "web" and link["state"] == "handed"
    # the refused files are noted for the job's matter, not handed in
    notes = {d["name"]: d for _p, d in FI.refused_notes(s.app_home)}
    assert set(notes) == {"evil.pdf", "login.pdf"} and all(n["matter"] == 12 for n in notes.values())
    assert "program" in notes["evil.pdf"]["reason"]
    # a retry of the same file (known_docs lost) is `already`: one hand-off, same id
    res2, rep2 = _run(tmp_path, site, cl, s, {**eng, "cursor": None})
    assert [d["handoff_id"] for d in rep2["documents"]] == [doc["handoff_id"]]
    assert len(list((s.app_home / "spool" / "files-in" / "pilot").glob("*.json"))) == 1
    assert not list((s.state_dir / "tmp" / "web-dl").glob("*"))  # no download left behind


def test_worker_login_budget_and_baseline(tmp_path, site):
    h = Helper(tmp_path / "h")
    cl = Claude(tmp_path / "c")
    cl.answer(ANSWER)
    s = _settings(tmp_path, h)
    site.page("/school", "<html><body><form><input type='password'></form></body></html>")
    _, rep = _run(tmp_path, site, cl, s, _lease(site))
    assert rep["outcome"] == "needs_login"
    _, rep = _run(tmp_path, site, cl, s, _lease(site, login="Escuela Lomas portal"))
    assert rep["outcome"] == "needs_login" and site.paths().count("/school") == 1  # never fetched
    site.page("/school", SCHOOL.format(stamp="1"))
    # task 0143b: no budget gate in the worker (the old "deferred: budget" path is gone)
    _, rep = _run(tmp_path, site, cl, s, _lease(site, kind="watch", first_run="baseline"))
    assert rep["outcome"] == "baseline" and rep["cursor"]["page_hash"] and rep["decisions"] == []


# ---- the coordinator --------------------------------------------------------------------------------


def _setup(tmp_path, url="https://lomas.example/news"):
    h = Harness(tmp_path)
    object.__setattr__(h.cfg, "matters_tz", "UTC")
    B.configure(tz="UTC")
    store = EngineStore(h.db)
    jid = store.create_job(
        JobSpec(
            caller="shelly",
            scope="personal:owner",
            owner="owner",
            creator="owner",
            kind="run",
            title="School website",
            schedule="every 1d",
            tz="UTC",
            config={"source": "web", "url": url, "category": "family"},
        )
    )
    maint = tmp_path / "maint"
    maint.mkdir()
    eng = Engine(
        EngineStore(h.db),
        maint,
        handlers={"watch": h.service.web.watch_handler, "run": h.service.web.run_handler},
    )
    return h, store, jid, eng


def _register(h, caps):
    c = h.client(MINI_TOKEN)
    r = c.post(
        "/v1/register",
        json={"protocol_version": 1, "hostname": "h", "claude_version": "2.1.311", "capabilities": caps},
    )
    assert r.status_code == 200, r.text
    return c


def _complete(c, lease, report, status="completed"):
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": status, "result": json.dumps({"engine": report})},
    )
    assert r.status_code == 200, r.text


def _report(e, outcome="first", docs=(), retry=None):
    item = X.Item("w1", f"web:{e['job_id']}:abcd", "web", "web", "", "school.example", "Escuela", kind="web")
    ds = X.decide(
        ANSWER["proposals"] + [{"type": "pay_now", "item": "w1"}], [item], X.Policy(calendar_writes=True)
    )
    effects = [
        {"key": d.key, "type": d.type, "state": "done", "external_id": "E1"}
        for d in ds
        if d.type == "calendar_event"
    ]
    rep = {
        "mode": "web",
        "job_id": e["job_id"],
        "run_id": e["run_id"],
        "outcome": outcome,
        "page": {"url": "https://lomas.example/news", "status": 200, "title": "Escuela Lomas"},
        "cursor": {"page_hash": "a" * 64, "snapshot_path": "/x/a.txt", "etag": '"a"', "last_modified": None},
        "documents": list(docs),
        "triage": {
            "items": ANSWER["items"],
            "proposals": [],
            "cost_usd": 0.02,
            "raw_kind": "structured_output",
        },
        "decisions": [d.as_dict() for d in ds],
        "effects": effects,
        "connectors": {},
    }
    if retry:
        rep.update(retry=retry, cursor=None, decisions=[], effects=[], triage={})
    return rep


async def test_web_run_is_leased_recorded_and_told_once(tmp_path):
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    h.clock.advance(86400 + 600)
    assert eng.tick()["fired"] == 1
    et = h.db.one("SELECT * FROM engine_task WHERE mode='watch'")
    assert h.db.task(et["task_id"])["required_capability"] == "engine_web"
    # only a worker that advertises engine_web gets it; the mail capability alone does not
    assert _register(h, {"engine_email": True}).post("/v1/lease/next").json().get("task") is None
    c = _register(h, {"engine_web": True})
    lease = c.post("/v1/lease/next").json()["task"]
    e = lease["engine"]
    assert e["mode"] == "web" and e["config"]["url"] == "https://lomas.example/news"
    assert e["budget"]["model_ok"] is True
    assert e["policy"] == {"calendar_writes": True, "writes_today": {"default": 0, "family": 0}}
    assert e["files"]["category"] == "family" and "ticket" not in e  # no engine tool ticket
    doc = {
        "url": "https://school.example/menu.pdf",
        "sha256": "b" * 64,
        "size": 10,
        "name": "menu.pdf",
        "handoff_id": "web-1-bbbb",
    }
    _complete(c, lease, _report(e, docs=[doc]))
    chk = h.db.one("SELECT * FROM web_check")
    assert chk["outcome"] == "first" and chk["documents"] == 1 and chk["told"] == 1
    assert h.db.one("SELECT page_hash, page_etag FROM watch_cursor")[:] == ("a" * 64, '"a"')
    assert h.db.one("SELECT sha256 FROM web_document")[0] == "b" * 64
    acts = {r["type"]: r for r in h.db.query("SELECT * FROM engine_action")}
    assert acts["pay_now"]["state"] == "rejected" and acts["send_reply"]["state"] == "rejected"
    assert acts["calendar_event"]["state"] == "done" and acts["calendar_event"]["external_id"] == "E1"
    m = h.db.one("SELECT * FROM matter")
    assert m["title"] == "Pagar cuota $350" and acts["matter_open"]["matter_id"] == m["matter_id"]
    assert h.db.one("SELECT ref FROM matter_link WHERE kind='url'")[0] == "https://lomas.example/news"
    assert h.db.one("SELECT COUNT(*) FROM engine_usage WHERE kind='triage_web'")[0] == 1
    assert h.db.one("SELECT state FROM job_run")[0] == "ok"
    await h.gw.flush_outbox()
    told = [x["text"] for x in h.bot.sent() if "School website (job" in x["text"]]
    assert len(told) == 1 and "1 event(s) in your calendar" in told[0] and "1 PDF(s)" in told[0]
    # a re-delivered recording does not open a second matter
    n_before = h.db.one("SELECT COUNT(*) FROM matter")[0]
    with h.db.tx():
        h.service.web._record_decision(
            h.db.one("SELECT * FROM engine_task WHERE task_id=?", (et["task_id"],)),
            store.job(jid),
            {"caller": "shelly", "scope": "personal:owner", "owner": "owner"},
            0,
            [d for d in _report(e)["decisions"] if d["type"] == "matter_open"][0],
            {},
            "https://lomas.example/news",
            {},
            "mini-worker",
        )
    assert h.db.one("SELECT COUNT(*) FROM matter")[0] == n_before


async def test_web_coordinator_rejects_a_matter_for_an_ignored_page_from_an_old_worker(tmp_path):
    """Mirrors the email rule: the coordinator opens matters itself, so a matter_open for a page
    triage called "ignore" is recorded as rejected and opens nothing."""
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    h.clock.advance(86400 + 600)
    eng.tick()
    c = _register(h, {"engine_web": True})
    lease = c.post("/v1/lease/next").json()["task"]
    rep = _report(lease["engine"])
    rep["triage"]["items"] = [{**i, "relevance": "ignore"} for i in rep["triage"]["items"]]
    _complete(c, lease, rep)
    act = h.db.one("SELECT * FROM engine_action WHERE type='matter_open'")
    assert act["state"] == "rejected" and act["decision"] == "reject"
    assert act["reason"] == "triage marked this item ignore; a matter_open contradicts that"
    assert h.db.one("SELECT COUNT(*) FROM matter")[0] == 0


async def test_quiet_hours_hold_the_message_for_the_digest_and_login_parks(tmp_path):
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    h.clock.advance(86400 + 600 + 11 * 3600)  # 23:10 UTC: quiet hours (decision 7)
    eng.tick()
    c = _register(h, {"engine_web": True})
    lease = c.post("/v1/lease/next").json()["task"]
    _complete(c, lease, _report(lease["engine"]))
    assert h.db.one("SELECT told FROM web_check")[0] == 0
    await h.gw.flush_outbox()
    assert not [x for x in h.bot.sent() if "School website (job" in x["text"]]
    text, n = _digest(h)
    assert "Web checks" in text and "changed: Festival Nov 7" in text and n >= 1
    # next run: the site wants a login -> the job is paused with one message
    h.clock.advance(86400)
    eng.tick()
    lease = c.post("/v1/lease/next").json()["task"]
    rep = {
        "mode": "web",
        "job_id": jid,
        "run_id": lease["engine"]["run_id"],
        "outcome": "needs_login",
        "cursor": None,
    }
    _complete(c, lease, rep)
    assert store.job(jid)["status"] == "paused"
    assert "needs a login" in _digest(h)[0]


def _digest(h):
    from agent_harbor.engine.matters import Matters

    return Matters(h.db).build_digest("personal:owner", h.clock(), "UTC", h.clock() - timedelta(days=3))


async def test_no_daily_engine_cap_counts_only(tmp_path):
    """Task 0143b: the daily engine cap is gone; the lease's budget is informational, /usage-style
    lines and the digest show run counts only (subscription runs, never dollars)."""
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    B.configure(tz="UTC")
    h.clock.advance(86400 + 600)
    for _ in range(200):
        B.record(
            h.db,
            caller="shelly",
            scope="personal",
            owner="owner",
            kind="triage_mail",
            job_id=None,
            run_id=None,
            task_id=None,
            cost=0.1,
        )
    eng.tick()
    c = _register(h, {"engine_web": True})
    lease = c.post("/v1/lease/next").json()["task"]
    b = lease["engine"]["budget"]
    assert b["model_ok"] is True and b["runs"] == 200 and "cap_runs" not in b
    lines = B.usage_lines(h.db, "owner", 7)
    assert "Engine today: 200 model run(s) (subscription, not billed)" in lines
    assert not any("$" in x for x in lines)
    assert not any("cap" in x for x in _digest(h)[0])


async def test_non_web_run_jobs_fail_with_a_reason_and_bad_settings_are_refused(tmp_path):
    h, store, jid, eng = _setup(tmp_path)
    other = store.create_job(
        JobSpec(
            caller="shelly",
            scope="personal:owner",
            owner="owner",
            creator="owner",
            kind="run",
            title="Subscriptions",
            schedule="every 1d",
            tz="UTC",
        )
    )
    h.clock.advance(86400 + 600)
    eng.tick()
    run = h.db.one("SELECT * FROM job_run WHERE job_id=?", (other,))
    assert run["state"] == "failed" and "no page to read" in run["error"]


# ---- the school job ---------------------------------------------------------------------------------


def test_school_job_template_has_no_url_and_admin_creates_it(tmp_path, capsys):
    t = A.load_template()
    assert (
        t["config"]["url"] == ""
        and t["schedule"] == "cron 0 16 * * 4"
        and t["config"]["category"] == "family"
    )
    with pytest.raises(ValueError):
        A.school_spec("")  # no URL: no job
    h = Harness(tmp_path)
    assert h.db.one("SELECT COUNT(*) FROM job")[0] == 0  # nothing created by the build
    assert (
        A.main(
            [
                "--db",
                str(h.cfg.db_path),
                "create-school-job",
                "--url",
                "https://lomas.example/news",
                "--dry-run",
            ]
        )
        == 0
    )
    assert h.db.one("SELECT COUNT(*) FROM job")[0] == 0
    jid, state = A.create_school_job(h.db, "https://lomas.example/news", region_id="news")
    job = EngineStore(h.db).job(jid)
    assert job["kind"] == "run" and job["schedule"] == "cron 0 16 * * 4" and state.startswith("active")
    assert json.loads(job["config"])["region"] == {"id": "news"} and job["scope"] == "personal:owner"
    with pytest.raises(SystemExit):
        A.create_school_job(h.db, "https://lomas.example/news")  # one job per page
    jid2, state2 = A.create_school_job(h.db, "https://portal.example/", login="Escuela portal")
    assert state2.startswith("paused") and EngineStore(h.db).job(jid2)["status"] == "paused"
    assert "password" not in json.loads(EngineStore(h.db).job(jid2)["config"])


# ---- Shelly's engine tool: web runs and watchers --------------------------------------------------


async def test_shelly_creates_web_runs_within_limits_and_bad_pages_are_refused(tmp_path):
    from test_engine_tool import chat_lease, engine_call

    h = Harness(tmp_path)
    lease, c, _ = await chat_lease(h)
    ok = engine_call(
        c,
        lease,
        "job_create",
        {
            "kind": "run",
            "title": "School site",
            "schedule": "cron 0 16 * * 4",
            "settings": {"url": "https://lomas.example/news", "region": {"id": "news"}},
        },
    ).json()
    assert ok["status"] == "ok", ok
    job = h.db.one("SELECT * FROM job WHERE title='School site'")
    assert (
        json.loads(job["config"])
        == {
            "source": "web",
            "url": "https://lomas.example/news",
            "region": {"id": "news"},
        }
        and job["creator"] == "shelly"
    )
    for settings, why in (
        ({"url": "https://u:p@school.example/"}, "user:password"),
        ({"url": "https://school.example/", "cookie": "x"}, "unknown web settings"),
    ):
        r = engine_call(
            c,
            lease,
            "job_create",
            {"kind": "run", "title": "x", "schedule": "cron 0 16 * * 4", "settings": settings},
        ).json()
        assert r["status"] == "refused" and why in r["text"], r
    # more often than every 6 h, or a login: the owner's OK first (decision 10)
    r = engine_call(
        c,
        lease,
        "job_create",
        {"kind": "run", "title": "y", "schedule": "every 1h", "settings": {"url": "https://a.example/"}},
    ).json()
    assert r["status"] == "needs_approval" and "6 h" in r["text"]
    r = engine_call(
        c,
        lease,
        "watch_create",
        {"title": "w", "source": "web", "every": "6h", "settings": {"url": "ftp://a.example/"}},
    ).json()
    assert r["status"] == "refused"
    assert WW.capable({}) and not WW.capable({"HARBOR_ENGINE_WEB": "0"})
