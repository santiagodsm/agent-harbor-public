"""Worker side of web jobs: fetch, diff, PDFs into the file pipeline, restricted triage, executor
(the design notes, 2.4, 2.5, 7.4; the design notes). Runs on the mini worker only
(engine tasks target `mini-worker`).

It lives in worker/, not engine/: the engine package never talks to the network or starts a
process (CLAUDE.md Rule 1, tests/test_engine_core.py). The pure parts are engine/web.py
(config, HTML -> text, diff, prompt), engine/triage.py (the restricted session's flags and output
check) and engine/executor.py (allowlist, ledger).

The fetch is deliberately plain and polite (PA 6, "fetch + diff in v1"; no JavaScript browser):
- http(s) only, no user:password@, at most 5 redirects, each hop checked again;
- the host must resolve to public addresses only (no loopback, private, link-local, multicast or
  reserved address), and the connection goes to the address that was checked, so a page cannot
  point Shelly at the coordinator API, harbor-files or the LAN (also after a redirect or a DNS
  change between check and connect);
- robots.txt is honoured for our product token (cached 24 h; 4xx = no rules; unreachable = do not
  fetch this run), Crawl-delay included, and at least MIN_GAP_S between requests to one host;
- timeouts on connect and on every read (30 s), size caps (page 2 MB, PDF 15 MB), at most 5 PDFs
  per run, conditional GET with the last ETag / Last-Modified (304 = unchanged, almost free for
  the site), `Accept-Encoding: identity` (no decompression bombs);
- a page that needs a login is not logged into (phase 4): the job parks and says so.

Snapshots of the page text (internal disk, decision 13: kept 30 days, for diffs):
`~/agent-harbor/data/engine/snapshots/<job>/<sha256>.txt`. PDFs are handed to the file pipeline
through W21's `engine.file_intake.hand_in` (channel `web`, the job's matter as the link;
integration wave B, OPERATIONS 30.3): harbor-files lands, dedupes and files them (FP 3.2); being
from the web they are untrusted (no enrichment until the Q11 switch is open, OPERATIONS 19).
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.robotparser
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from agent_harbor.awareness.models import check_lease_model  # task 0077
from agent_harbor.engine import executor as X
from agent_harbor.engine import triage as T
from agent_harbor.engine import web as W
from agent_harbor.engine.web_path import ENGINE_WEB
from agent_harbor.worker import engine_email as E
from agent_harbor.worker.runner_claude import RunResult

__all__ = ["ENGINE_WEB", "Fetcher", "FetchBlocked", "FetchError", "WebSettings", "capable", "run_web_task"]

log = logging.getLogger("agent_harbor.engine.web_worker")

APP = Path.home() / "agent-harbor"
MAX_REDIRECTS = 5
MIN_GAP_S = 5.0  # between two requests to the same host
MAX_CRAWL_DELAY_S = 30.0
ROBOTS_TTL_S = 24 * 3600
ROBOTS_MAX_BYTES = 512 * 1024
REDIRECTS = (301, 302, 303, 307, 308)


def capable(env=None) -> bool:
    """Advertised as `engine_web` unless HARBOR_ENGINE_WEB=0. Web reads need no grant; engine
    tasks only ever target the mini worker, and no web job exists until the owner creates one."""
    env = os.environ if env is None else env
    return env.get("HARBOR_ENGINE_WEB", "1") != "0"


@dataclass
class WebSettings:
    state_dir: Path = APP / "run" / "engine"
    snapshots: Path = APP / "data" / "engine" / "snapshots"
    app_home: Path = APP  # tmp/web and spool/files-in live under it (harbor-files' home)
    helper: Path = APP / "libexec" / "harbor-mac"
    connectors: Path = APP / "config" / X.CONNECTORS_FILE
    triage_model: str = T.DEFAULT_MODEL
    triage_timeout_s: int = T.DEFAULT_TIMEOUT_S
    memory_gate: bool = True
    timeout_s: float = 30.0
    min_gap_s: float = MIN_GAP_S
    allow_private: bool = False  # tests only (a local test server); never set in production
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None) -> WebSettings:
        env = os.environ if env is None else env
        e = E.EngineSettings.from_env(env)
        return cls(
            state_dir=e.state_dir,
            helper=e.helper,
            connectors=e.connectors,
            triage_model=e.triage_model,
            triage_timeout_s=e.triage_timeout_s,
            memory_gate=e.memory_gate,
        )


# ---- the polite, guarded fetcher -------------------------------------------------------------------


class FetchError(Exception):
    """The page could not be read this time (timeout, HTTP error, too large ...)."""


class FetchBlocked(FetchError):
    """Not allowed to fetch: robots.txt, a private address, a scheme that is not http(s)."""


@dataclass
class Response:
    status: int
    url: str
    headers: dict[str, str]
    body: bytes


class _Conn(http.client.HTTPConnection):
    """Connects to the address that was checked, not to whatever the name resolves to later."""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _TLSConn(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        # certificate checked against the NAME (server_hostname), as a browser would
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return not (
        a.is_private
        or a.is_loopback
        or a.is_link_local
        or a.is_multicast
        or a.is_reserved
        or a.is_unspecified
        or (
            isinstance(a, ipaddress.IPv4Address) and a in ipaddress.ip_network("100.64.0.0/10")
        )  # tailnet/CGNAT
    )


class Fetcher:
    def __init__(
        self,
        state_dir: Path,
        *,
        timeout_s: float = 30.0,
        min_gap_s: float = MIN_GAP_S,
        allow_private: bool = False,
        resolver: Callable | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        tick: Callable[[], bool] = lambda: True,
    ):
        self.state_dir = Path(state_dir)
        self.timeout_s = timeout_s
        self.min_gap_s = min_gap_s
        self.allow_private = allow_private
        self.resolver = resolver or socket.getaddrinfo
        self.sleep = sleep
        self.clock = clock
        self.tick = tick
        self._last: dict[str, float] = {}
        self._gap: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # -- checks --

    def _parts(self, url: str):
        try:
            p = urlsplit(url)
            port = p.port
        except ValueError as e:
            raise FetchBlocked(f"bad url: {e}") from None
        if p.scheme not in ("http", "https") or not p.hostname:
            raise FetchBlocked("only http(s) addresses")
        if p.username or p.password:
            raise FetchBlocked("addresses with user:password@ are not fetched")
        port = port or (443 if p.scheme == "https" else 80)
        return p, p.hostname.lower(), port

    def _resolve(self, host: str, port: int) -> str:
        try:
            infos = self.resolver(host, port, 0, socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            raise FetchError(f"cannot resolve {host}: {e}") from None
        ips = [i[4][0] for i in infos]
        if not ips:
            raise FetchError(f"cannot resolve {host}")
        if not self.allow_private:
            bad = [ip for ip in ips if not _public(ip)]
            if bad:
                # every address must be public: one private answer could be the one used
                raise FetchBlocked(f"{host} points to a private or local address; not fetched")
        return ips[0]

    def _wait(self, key: str) -> None:
        gap = self._gap.get(key, self.min_gap_s)
        last = self._last.get(key)
        if last is not None:
            left = last + gap - self.clock()
            if left > 0:
                self.sleep(left)
        self._last[key] = self.clock()

    # -- robots.txt --

    def _robots_for(self, scheme: str, host: str, port: int):
        key = f"{scheme}://{host}:{port}"
        if key in self._robots:
            return self._robots[key]
        cache = self.state_dir / "robots" / (re.sub(r"[^a-z0-9.-]", "_", key.lower())[:150] + ".json")
        data = None
        try:
            data = json.loads(cache.read_text())
            if time.time() - float(data.get("at", 0)) > ROBOTS_TTL_S:
                data = None
        except (OSError, ValueError, AttributeError):
            data = None
        if data is None:
            default = 443 if scheme == "https" else 80
            url = f"{scheme}://{host}{'' if port == default else f':{port}'}/robots.txt"
            try:
                r = self.get(url, max_bytes=ROBOTS_MAX_BYTES, accept="text/plain", check_robots=False)
                data = {"at": time.time(), "status": r.status, "text": r.body.decode("utf-8", "replace")}
            except FetchBlocked:
                raise
            except FetchError as e:
                # RFC 9309: unreachable robots.txt = assume everything is disallowed (this run)
                raise FetchBlocked(f"robots.txt of {host} unreachable ({e}); not fetched this time") from None
            try:
                cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                cache.write_text(json.dumps(data))
            except OSError:
                pass
        status = int(data.get("status") or 0)
        if 400 <= status < 500:
            rp = None  # no robots.txt: no rules
        elif 200 <= status < 300:
            rp = urllib.robotparser.RobotFileParser()
            rp.parse(str(data.get("text") or "").splitlines())
        else:
            raise FetchBlocked(f"robots.txt of {host} answered {status}; not fetched this time")
        self._robots[key] = rp
        if rp is not None:
            delay = rp.crawl_delay(W.ROBOTS_TOKEN)
            if delay:
                self._gap[host] = min(max(float(delay), self.min_gap_s), MAX_CRAWL_DELAY_S)
        return rp

    # -- the request --

    def get(
        self,
        url: str,
        *,
        max_bytes: int,
        accept: str,
        headers: dict | None = None,
        check_robots: bool = True,
    ) -> Response:
        for _ in range(MAX_REDIRECTS + 1):
            p, host, port = self._parts(url)
            if check_robots:
                rp = self._robots_for(p.scheme, host, port)
                if rp is not None and not rp.can_fetch(W.ROBOTS_TOKEN, url):
                    raise FetchBlocked(f"robots.txt of {host} does not allow {p.path or '/'}")
            ip = self._resolve(host, port)
            if self.tick() is False:
                raise FetchError("lease lost")
            self._wait(host)
            r = self._once(p, host, port, ip, max_bytes, accept, headers or {})
            if r.status in REDIRECTS and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                headers = None  # validators belong to the first address only
                continue
            r.url = url
            return r
        raise FetchError("too many redirects")

    def _once(self, p, host, port, ip, max_bytes, accept, headers) -> Response:
        if p.scheme == "https":
            conn = _TLSConn(host, port, ip, self.timeout_s, ssl.create_default_context())
        else:
            conn = _Conn(host, port, ip, self.timeout_s)
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        hdrs = {
            "User-Agent": W.USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "identity",
            "Connection": "close",
            **{k: v for k, v in headers.items() if k in ("If-None-Match", "If-Modified-Since") and v},
        }
        deadline = time.monotonic() + 2 * self.timeout_s
        try:
            conn.request("GET", path, headers=hdrs)
            resp = conn.getresponse()
            h = {k.lower(): v for k, v in resp.getheaders()}
            length = h.get("content-length", "")
            if length.isdigit() and int(length) > max_bytes:
                raise FetchError(f"too large ({int(length)} bytes, cap {max_bytes})")
            chunks, n = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise FetchError("too slow")
                b = resp.read(65536)
                if not b:
                    break
                n += len(b)
                if n > max_bytes:
                    raise FetchError(f"too large (over {max_bytes} bytes)")
                chunks.append(b)
            return Response(resp.status, "", h, b"".join(chunks))
        except (OSError, http.client.HTTPException) as e:
            raise FetchError(f"{type(e).__name__}: {e}"[:300]) from None
        finally:
            conn.close()


# ---- helpers ---------------------------------------------------------------------------------------


def _charset(headers: dict, body: bytes) -> str:
    m = re.search(r"charset=([A-Za-z0-9_.:-]+)", headers.get("content-type", ""))
    if not m:
        m = re.search(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_.:-]+)", body[:4096], re.I)
        name = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    else:
        name = m.group(1)
    try:
        "".encode(name)
        return name
    except LookupError:
        return "utf-8"


def _safe_name(url: str) -> str:
    base = urlsplit(url).path.rsplit("/", 1)[-1] or "document.pdf"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-.")[:80] or "document"
    return stem if stem.lower().endswith(".pdf") else stem + ".pdf"


def _snapshot_text(s: WebSettings, path: str | None) -> str | None:
    """The previous version's text, only from inside our snapshot folder."""
    if not path:
        return None
    p = Path(path)
    try:
        if not p.resolve().is_relative_to(s.snapshots.resolve()) or p.is_symlink():
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _write_snapshot(s: WebSettings, job_id: int, sha: str, text: str) -> Path:
    d = s.snapshots / str(int(job_id))
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / f"{sha}.txt"
    if not p.exists():
        tmp = d / f".{sha}.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
    _prune(d, keep={p.name})
    return p


def _prune(d: Path, keep: set[str]) -> None:
    """Decision 13: page text kept 30 days. The newest version always stays (it is the base of the
    next diff)."""
    cutoff = time.time() - W.SNAPSHOT_KEEP_DAYS * 86400
    for f in d.glob("*.txt"):
        try:
            if f.name not in keep and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _result(ok: bool, report: dict, error: str | None = None, cost=None, turns=None, ms=None) -> RunResult:
    return RunResult(
        ok,
        json.dumps({"engine": report}, ensure_ascii=False, sort_keys=True),
        error,
        None,
        cost,
        turns,
        ms,
        None,
    )


# ---- entry point -----------------------------------------------------------------------------------


def run_web_task(cfg, task: dict, agent_label: str, tick=lambda: True, settings: WebSettings | None = None):
    """Entry point from worker/daemon.py. Never raises: every failure is a reported outcome."""
    s = settings or WebSettings.from_env()
    eng = task.get("engine")
    if not isinstance(eng, dict) or eng.get("mode") not in ("web", "answer", "closed"):
        return _result(False, {"mode": None}, "web task without engine lease data; refused")
    if eng["mode"] != "web":
        return _result(True, {"mode": eng["mode"], "action_id": eng.get("action_id")})
    try:
        return _web(cfg, eng, s, tick)
    except Exception as e:  # noqa: BLE001 - a bug must become a failed run, not a dead worker
        log.exception("web task %s failed", task.get("task_id"))
        rep = {"mode": "web", "job_id": eng.get("job_id"), "run_id": eng.get("run_id"), "outcome": "error"}
        rep["note"] = f"{type(e).__name__}: {e}"[:300]
        return _result(False, rep, rep["note"])


def _web(cfg, eng: dict, s: WebSettings, tick):
    conf = eng.get("config") or {}
    job_id = int(eng["job_id"])
    rep: dict = {
        "mode": "web",
        "job_id": job_id,
        "run_id": eng.get("run_id"),
        "outcome": "error",
        "cursor": None,  # None: the page version is not taken in (next run compares to the old one)
        "documents": [],
        "decisions": [],
        "effects": [],
        "connectors": {},
    }
    if conf.get("login"):
        # PA 7.4 step 4: login sites are phase 4 (browser automation). Never fetched with a login.
        rep["outcome"], rep["note"] = "needs_login", "the job names a login; login sites are phase 4"
        return _result(True, rep)
    url = conf["url"]
    cur = eng.get("cursor") or None
    prev_text = _snapshot_text(s, (cur or {}).get("snapshot_path")) if cur else None
    validators = {}
    if cur and prev_text is not None:
        validators = {
            "If-None-Match": cur.get("etag") or "",
            "If-Modified-Since": cur.get("last_modified") or "",
        }
    f = Fetcher(
        s.state_dir,
        timeout_s=s.timeout_s,
        min_gap_s=s.min_gap_s,
        allow_private=s.allow_private,
        tick=tick,
    )
    try:
        r = f.get(url, max_bytes=W.PAGE_MAX_BYTES, accept="text/html,text/plain;q=0.8", headers=validators)
    except FetchBlocked as e:
        rep["outcome"], rep["note"] = "blocked", str(e)[:300]
        return _result(False, rep, rep["note"])
    except FetchError as e:
        rep["outcome"], rep["note"] = "error", str(e)[:300]
        return _result(False, rep, rep["note"])
    rep["page"] = {"url": r.url, "status": r.status}
    keep = {
        "etag": r.headers.get("etag") or (cur or {}).get("etag"),
        "last_modified": r.headers.get("last-modified") or (cur or {}).get("last_modified"),
    }
    if r.status == 304 and cur:
        rep["outcome"] = "unchanged"
        rep["cursor"] = {"page_hash": cur["page_hash"], "snapshot_path": cur.get("snapshot_path"), **keep}
        return _result(True, rep)
    if r.status == 401:
        rep["outcome"], rep["note"] = "needs_login", "the site answered 401 (login required)"
        return _result(True, rep)
    if r.status != 200:
        rep["outcome"], rep["note"] = "error", f"HTTP {r.status}"
        return _result(False, rep, rep["note"])
    ctype = r.headers.get("content-type", "text/html").split(";", 1)[0].strip().lower()
    if ctype not in ("text/html", "application/xhtml+xml", "text/plain"):
        rep["outcome"], rep["note"] = "error", f"not a web page ({ctype})"
        return _result(False, rep, rep["note"])
    html = r.body.decode(_charset(r.headers, r.body), "replace")
    page = W.extract(html, conf.get("region"), ctype)
    rep["page"]["title"] = page.title
    if W.looks_like_login(page, r.status, conf.get("region")):
        rep["outcome"], rep["note"] = "needs_login", "the page asks for a password"
        return _result(True, rep)
    if not page.region_found:
        rep["outcome"], rep["note"] = "error", "the configured region is not on the page any more"
        return _result(False, rep, rep["note"])
    if not page.text:
        rep["outcome"], rep["note"] = "error", "no text on the page (it may need JavaScript)"
        return _result(False, rep, rep["note"])
    sha = W.page_hash(page.text)
    if cur and sha == cur.get("page_hash"):
        rep["outcome"] = "unchanged"
        rep["cursor"] = {"page_hash": sha, "snapshot_path": cur.get("snapshot_path"), **keep}
        return _result(True, rep)
    snap = _write_snapshot(s, job_id, sha, page.text)
    taken = {"page_hash": sha, "snapshot_path": str(snap), **keep}
    first = cur is None or prev_text is None
    if first and eng.get("first_run") == "baseline":
        rep["outcome"], rep["cursor"] = "baseline", taken  # a watcher's first look: nothing triaged
        return _result(True, rep)
    # From here a model run is needed: memory (PA 2.4) first (task 0143b: no daily budget). Not
    # taking the version in means the next run compares against the old one again: nothing is lost.
    ok, why = E._memory_ok(E.EngineSettings(state_dir=s.state_dir, memory_gate=s.memory_gate))
    if not ok:
        rep["outcome"], rep["retry"] = "deferred", f"memory: {why}"
        return _result(True, rep)
    item = W.item_id(job_id, sha)
    # PDFs linked from the region (PA 7.4: once per hash, into the file pipeline)
    if conf.get("pdfs", True):
        rep["documents"] = _pdfs(f, r.url, page.links, eng, s, item)
    text = page.text[: W.MAX_DIFF_CHARS] if first else W.diff_text(prev_text or "", page.text)
    if not text.strip():
        text = page.text[: W.MAX_DIFF_CHARS]
    host = W.host_of(r.url)
    aw_text = eng.get("awareness") if isinstance(eng.get("awareness"), str) and eng["awareness"] else None
    prompt = W.build_web_prompt(
        title=page.title or eng.get("title") or host,
        host=host,
        text=text,
        first=first,
        brief=str(eng.get("brief") or ""),
        today=datetime.now().astimezone().date().isoformat(),
        tz=_tz(),
        documents=[d["name"] for d in rep["documents"]],
        preferences=[str(p) for p in eng.get("preferences") or []],
        awareness=aw_text,  # task 0086 (A5): coordinator text, before the fence
    )
    ck = hashlib.sha256(f"web:{job_id}:{(cur or {}).get('page_hash')}:{sha}".encode()).hexdigest()
    cached = E._cache_get(E.EngineSettings(state_dir=s.state_dir), ck)
    # task 0077: the lease's model (coordinator policy), else this worker's setting; checked again
    triage_model = check_lease_model(eng.get("model") or s.triage_model, "triage_web")
    if cached is not None:
        tri = T.TriageResult(cached["items"], cached["proposals"], 0.0, 0, 0, "cache")
    else:
        try:
            tri = E.run_triage(
                [],
                claude_bin=cfg.claude_bin,
                work_root=s.state_dir / "tmp",
                today="",
                tz="",
                model=triage_model,
                timeout_s=s.triage_timeout_s,
                tick=tick,
                prompt=prompt,
                system_prompt=W.WEB_SYSTEM_PROMPT,
                keys={"w1"},
            )
        except T.TriageError as e:
            # the version is not taken in: the same change is read again next run
            rep["outcome"], rep["note"] = "error", f"triage: {e}"[:300]
            return _result(False, rep, rep["note"])
        E._cache_put(
            E.EngineSettings(state_dir=s.state_dir), ck, {"items": tri.items, "proposals": tri.proposals}
        )
    rep["triage"] = {
        "items": tri.items,
        "proposals": tri.proposals,
        "cost_usd": tri.cost_usd,
        "num_turns": tri.num_turns,
        "duration_ms": tri.duration_ms,
        "raw_kind": tri.raw_kind,
        "model": triage_model,  # task 0077: engine_usage.model
    }
    if aw_text and tri.raw_kind in ("structured_output", "result"):
        rep["triage"]["awareness_sha256"] = E.awareness_sha(aw_text)  # task 0086 (A5)
    failing = {k for k, v in (eng.get("connectors") or {}).items() if v == "failing"}
    sw = X.read_connector_switch(s.connectors)  # inert until the permissions session
    pol = X.Policy(
        calendar_writes=bool((eng.get("policy") or {}).get("calendar_writes")) and sw["calendar"],
        reminder_writes=sw["reminders"],
        failing=frozenset(failing),
        writes_today=(eng.get("policy") or {}).get("writes_today") or {},  # informational (0143b)
    )
    rel = next((i.get("relevance") for i in tri.items if isinstance(i, dict) and i.get("item") == "w1"), None)
    xitem = X.Item(
        "w1",
        item,
        "web",
        "web",
        "",
        host,
        page.title or str(eng.get("title") or ""),
        kind="web",
        relevance=rel,
    )
    decisions = X.decide(tri.proposals, [xitem], pol)
    ex = X.Executor(E.HarborMac(s.helper), X.Ledger(s.state_dir / "ledger"))
    effects = ex.perform(decisions, eng.get("known") or {})
    for c in ex.failing:
        rep["connectors"][c] = {"state": "failing", "reason": "not_authorized or setup missing"}
    rep["decisions"] = [d.as_dict() for d in decisions]
    rep["effects"] = [e.as_dict() for e in effects]
    rep["outcome"] = "first" if first else "changed"
    rep["cursor"] = taken
    return _result(True, rep, cost=tri.cost_usd, turns=tri.num_turns, ms=tri.duration_ms)


def _tz() -> str:
    from agent_harbor.engine.jobs import local_tz_name

    return local_tz_name()


def _pdfs(f: Fetcher, page_url: str, links, eng: dict, s: WebSettings, item: str) -> list[dict]:
    """Download the PDFs linked from the region (new addresses first, at most MAX_PDFS_PER_RUN) and
    hand each new one (by SHA-256) to the file pipeline. Skipped when harbor-files has not run on
    this machine (no catalog or spool): they are picked up on a later change.

    integration (wave B): the hand-off goes through W21's `engine.file_intake.hand_in`, the one
    entry point for untrusted machine sources (OPERATIONS 30.3), instead of writing the spool file
    here: the real-type check (a ".pdf" that is an HTML login page or a program is refused), the
    staging rules, W21's caps (25 MB per file, 100 MB per run; our own 15 MB fetch cap is lower)
    and the link sidecar that lets the matter desk (gateway/matter_files.py) tie the file to the
    job's matter. Channel `web` = untrusted: no caption, no enrichment while the Q11 switch is
    closed (OPERATIONS 19); this function never opens that switch.

    Matter link: only the job's own matter (`files.matter_id`). Deliberately NOT `item=url:<page>`:
    the matter desk resolves a url item to the newest matter ever linked to that page, so a menu
    PDF would land on an unrelated older matter of the same school page (and before this run's
    matter exists). Without a matter the file gets the regular file card.

    Once per hash: `known_docs` (web_document rows) skips files handed in before; the hand-off id is
    derived from (`web:<job>`, content), so a retried run gets `already` and is recorded again."""
    from agent_harbor.engine import file_intake as FI

    files = eng.get("files") or {}
    if not FI.pipeline_ready(s.app_home):
        return []
    caller = str(files.get("caller") or FI.CALLER)
    mid = files.get("matter_id")
    matter_id = int(mid) if isinstance(mid, int) and not isinstance(mid, bool) else None
    job_id = int(eng["job_id"])
    known = set(eng.get("known_docs") or [])
    seen_urls = set(eng.get("seen_urls") or [])
    urls = []
    for href, _label in W.pdf_hrefs(links):
        u = urljoin(page_url, href)
        if urlsplit(u).scheme in ("http", "https") and u not in urls:
            urls.append(u)
    urls.sort(key=lambda u: u in seen_urls)  # new addresses first (stable)
    out = []
    budget = FI.MAX_RUN_BYTES
    work = s.state_dir / "tmp" / "web-dl"
    for u in urls[: W.MAX_PDFS_PER_RUN]:
        try:
            r = f.get(u, max_bytes=min(W.PDF_MAX_BYTES, FI.MAX_FILE_BYTES), accept="application/pdf")
        except FetchError as e:
            log.info("web job %s: PDF %s not fetched: %s", job_id, u[:120], e)
            continue
        if r.status != 200 or not r.body:
            continue
        sha = hashlib.sha256(r.body).hexdigest()
        doc = {"url": u[:2000], "sha256": sha, "size": len(r.body), "name": _safe_name(u)}
        if sha in known:
            continue  # this exact file was handed over before
        if len(r.body) > budget:
            log.info("web job %s: PDF %s over this run's size budget", job_id, u[:120])
            continue
        label = f"{eng.get('title') or W.host_of(u)}: {doc['name']}"[:300]
        try:
            work.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = work / f"{job_id}-{sha[:16]}.part"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(r.body)
            res = FI.hand_in(
                s.app_home,
                tmp,
                channel="web",
                original_name=doc["name"],
                declared_type=r.headers.get("content-type"),
                matter_id=matter_id,
                key=f"web:{job_id}",
                label=label,
                source={"received_at": datetime.now(UTC).isoformat(timespec="seconds")},
                hint={"category": str(files.get("category") or "")},
                max_bytes=min(W.PDF_MAX_BYTES, FI.MAX_FILE_BYTES),
                caller=caller,
                move=True,
            )
        except OSError as e:
            # not recorded: the same file is tried again on the next change
            log.warning("web job %s: hand-off of %s failed: %s", job_id, u[:120], e)
            continue
        finally:
            (work / f"{job_id}-{sha[:16]}.part").unlink(missing_ok=True)
        if res.state == "refused":
            # not a PDF after all (an HTML error or login page, a program ...): never handed in and
            # not recorded, so it is not named to triage; noted on the job's matter when there is one
            log.info("web job %s: %s refused: %s", job_id, u[:120], res.reason)
            if matter_id is not None:
                try:
                    FI.record_refused(
                        s.app_home, res, channel="web", matter_id=matter_id, label=label, caller=caller
                    )
                except (OSError, FI.IntakeRefused):
                    pass
            continue
        known.add(sha)
        budget -= res.size
        doc["handoff_id"] = res.handoff
        out.append(doc)
    return out
