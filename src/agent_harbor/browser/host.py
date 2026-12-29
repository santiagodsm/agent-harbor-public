"""The per-task browser host (the design notes; task 0107 B1).

Not a service: started by the launcher (from the worker's MCP server or an in-process caller) as
`<venv>/bin/python -I -m agent_harbor.browser.host --spec <file>` in its own session
(`start_new_session=True`), so it survives the Claude session ending at an Ask park and is killed
as one tree. No LaunchAgent, no selfheal entry (design 11): it lives at most 30 minutes per run and
60 minutes per task, and exits after 5 idle minutes.

Start, in order: the 6.1 port check (lsof + serve status), bind the backend port on 127.0.0.1
(the bind is the last check; a failed bind falls through to the next port), record the ports
(browser-ports.json and the pid file), re-point only our own serve entry if a fallback moved it,
launch Chromium (30 s), open the unix socket `<home>/run/browser/host.sock` (0600, dir 0700), then
report ready. Any failure before ready writes the reason ("not now: no free port", ...) to the
start-result file and exits; nothing is left bound.

Requests: one JSON line per connection on the unix socket, one JSON answer
`{"ok", "text", "data"}`. Every request names person, scope and task; a request for another task
or person is refused (one browser at a time on the mini). Ops: open, read, act, screenshot, wait,
close, ping, park (B2). Playwright runs only on the main thread; other threads hand work to it
with `Host.submit(fn)` (B3's screencast uses that).

Hooks for later packages (clean, no B2/B3 code here):
- B2 gates: `agent_harbor.browser.gates.check(...)` replaces guard.default_gate (guard.gate_fn);
  `act` passes the request's `grant` to it. Op `park` {"until": epoch} keeps the host alive past
  the idle timeout while a takeover Ask is live (never past the deadline); the reaper reads
  `parked_until` from the pid file.
- B3 viewer: if `agent_harbor.browser.viewer` exists, `viewer.attach(host, sock)` gets the bound
  backend socket (127.0.0.1:<backend>) and this Host (`host.driver.page`, `host.submit`,
  `host.memory_hooks`, `host.session_id`, `host.spec`); without it the socket answers 503.
- Memory "shed" (design 4.2): every callable in `host.memory_hooks` runs (stop the screencast).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import select
import signal
import socket
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent_harbor.browser import audit as A
from agent_harbor.browser import detector, guard, memory, paths, ports, profiles

log = logging.getLogger("agent_harbor.browser.host")

LAUNCH_S = 30.0
NAV_S = 30.0
ACTION_S = 10.0
OP_S = 60.0
IDLE_S = 300.0
LIFE_S = 1800.0
ABSOLUTE_S = 3600.0
TEXT_CAP = 20_000
MAX_SHOTS = 30
WAIT_MAX_S = 20.0
ACT_OPS = ("click", "type", "select")
CLOSE_REASONS = ("done", "idle", "deadline", "memory", "reaper", "error")  # browser_session CHECK


@dataclass
class Spec:
    task_id: int | None
    person: str
    scope: str
    caller: str
    owner: str
    profile_key: str
    profile_dir: str
    throwaway: bool
    home: str
    deadline: float  # epoch: min(start + 30 min, first start of the task + 60 min)
    started: float
    result_path: str = ""
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> Spec:
        keys = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in keys})


def _ok(text: str, /, **data) -> dict:  # positional-only: `text` may also be a data key
    return {"ok": True, "text": text, "data": data}


def _fail(text: str, /, **data) -> dict:  # positional-only: `text` may also be a data key
    return {"ok": False, "text": text, "data": data}


class Host:
    def __init__(
        self,
        spec: Spec,
        driver,
        *,
        audit: A.Audit | None = None,
        clock=time.time,
        resolver=None,
        gate=None,
        detect=detector.detect,
    ):
        self.spec = spec
        self.driver = driver
        self.home = Path(spec.home)
        self.audit = audit or A.Audit(
            self.home, actor=spec.caller, person=spec.person, scope=spec.scope, task_id=spec.task_id
        )
        self.clock = clock
        self.resolver = resolver
        self.gate = gate or guard.gate_fn()
        self.detect = detect
        self.closed: str | None = None
        self.last_op = clock()
        self.shots = 0
        self.refs: dict[str, dict] = {}
        self.session_id: int | None = None
        self.ports: dict = {}
        self.parked_until: float | None = None
        self.memory_hooks: list = []
        self.monitor = memory.Monitor()
        self._work: queue.Queue = queue.Queue()

    # -- lifecycle --

    def launch(self) -> None:
        dl = None
        if not self.spec.throwaway:
            sub = str(self.spec.task_id) if self.spec.task_id is not None else "adhoc"
            dl = paths.private_dir(paths.downloads_dir(self.home) / self.spec.person / sub)
        self.driver.launch(Path(self.spec.profile_dir), downloads_dir=dl, timeout_s=LAUNCH_S)
        self.session_id = self.audit.session_start(
            owner=self.spec.owner,
            profile_key=self.spec.profile_key,
            throwaway=self.spec.throwaway,
            ports=self.ports,
            rss_kb=None,
            deadline_at=datetime.fromtimestamp(self.spec.deadline, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.audit.event(
            "browser.launch",
            profile_key=self.spec.profile_key,
            throwaway=self.spec.throwaway,
            ports=self.ports,
            session_id=self.session_id,
            launch_args=list(getattr(self.driver, "launch_args", []) or []),
        )

    def shutdown(self, reason: str) -> None:
        if reason not in CLOSE_REASONS:
            reason = "error"
        if self.closed != "shutdown":
            try:
                self.driver.close()
            except Exception as e:  # noqa: BLE001 - closing must always finish the cleanup
                log.warning("browser close: %s", e)
            pdir = Path(self.spec.profile_dir)
            if self.spec.throwaway:
                profiles.remove_throwaway(self.home, pdir)
            else:
                profiles.clean_caches(pdir)
            self.audit.event("browser.close", reason=reason, rss_kb_peak=self.monitor.peak_kb or None)
            self.audit.session_close(self.session_id, reason, self.monitor.peak_kb or None)
        self.closed = "shutdown"

    def due(self, now: float | None = None) -> str | None:
        """Why the host must close now (design 4.3), or None."""
        now = self.clock() if now is None else now
        if self.closed is not None:
            return self.closed if self.closed in CLOSE_REASONS else None
        if now >= self.spec.deadline:
            return "deadline"
        parked = self.parked_until is not None and now < self.parked_until
        if not parked and now - self.last_op >= IDLE_S:
            return "idle"
        return None

    def submit(self, fn) -> Future:
        """Run fn() on the main (Playwright) thread between ops; B3 uses this."""
        f: Future = Future()
        self._work.put((fn, f))
        return f

    def drain(self) -> None:
        while True:
            try:
                fn, f = self._work.get_nowait()
            except queue.Empty:
                return
            try:
                f.set_result(fn())
            except Exception as e:  # noqa: BLE001
                f.set_exception(e)

    # -- memory (design 4.2) --

    def memory_step(self, now: float, rss_kb: int | None, pressure: int | None) -> str | None:
        act = self.monitor.step(now, rss_kb, pressure)
        if act == "shed":
            self.audit.event("browser.memory", "shed", rss_kb=rss_kb, pressure=pressure)
            for h in list(self.memory_hooks):
                try:
                    h()
                except Exception as e:  # noqa: BLE001
                    log.warning("memory hook failed: %s", e)
        elif act == "close":
            self.audit.event("browser.memory", "close", rss_kb=rss_kb, pressure=pressure)
            self.closed = "memory"
        return act

    # -- requests --

    def handle(self, req: dict) -> dict:
        if not isinstance(req, dict):
            return _fail("bad request")
        if self.closed is not None:
            return _fail(f"closed: {self.closed}", closed=self.closed)
        if (req.get("person"), req.get("scope"), req.get("task_id")) != (
            self.spec.person,
            self.spec.scope,
            self.spec.task_id,
        ):
            return _fail("refused: the browser is in use by another task", busy=True)
        op = req.get("op")
        self.last_op = self.clock()
        try:
            if op == "ping":
                return _ok("ok", session_id=self.session_id, ports=self.ports)
            if op == "open":
                return self.op_open(str(req.get("url") or ""))
            if op == "read":
                return self.op_read()
            if op == "act":
                return self.op_act(
                    str(req.get("action") or ""),
                    str(req.get("ref") or ""),
                    req.get("value"),
                    req.get("grant"),
                )
            if op == "screenshot":
                return self.op_screenshot()
            if op == "wait":
                return self.op_wait(req.get("seconds"))
            if op == "park":
                return self.op_park(req.get("until"))
            if op == "close":
                self.closed = "done"
                return _ok("closed")
        except Exception as e:  # noqa: BLE001 - one failed op never kills the host
            log.warning("browser op %s failed: %s", op, type(e).__name__)
            return _fail(f"{op} failed: {type(e).__name__}: {str(e)[:200]}")
        return _fail(f"unknown op {op!r}")

    def _state(self) -> tuple[dict, str | None]:
        info = self.driver.info()
        hit = self.detect(
            info.get("url", ""), info.get("title", ""), info.get("html", ""), info.get("frames", ())
        )
        if hit:
            self.audit.event("browser.needs_human", kind=hit, host=A.site(info.get("url", "")))
        return info, hit

    def _human_note(self, hit: str | None) -> str:
        if not hit:
            return ""
        return (
            f" The page needs a human ({hit}). Do not type passwords or codes; call browser_takeover"
            f" with reason {hit!r}."
        )

    def op_open(self, url: str) -> dict:
        kw = {"resolver": self.resolver} if self.resolver is not None else {}
        err = guard.check_url(url, **kw)
        if err:
            self.audit.event("browser.navigate", "refused", target=A.safe_url(url), reason=err)
            return _fail(f"refused: {err}")
        self.driver.goto(url, NAV_S)
        self.refs = {}
        info, hit = self._state()
        self.audit.event("browser.navigate", target=A.safe_url(info.get("url", "")))
        return _ok(
            "page opened (title and address below)" + self._human_note(hit),
            session_id=self.session_id,
            url=info.get("url", ""),
            title=info.get("title", ""),
            needs_human=hit,
        )

    def op_read(self) -> dict:
        info, hit = self._state()
        text = self.driver.text(TEXT_CAP)
        els = self.driver.snapshot()
        self.refs = {e["ref"]: e for e in els if isinstance(e, dict) and e.get("ref")}
        return _ok(
            "page read" + self._human_note(hit),
            url=info.get("url", ""),
            title=info.get("title", ""),
            text=text[:TEXT_CAP],
            elements=els,
            needs_human=hit,
        )

    def op_act(self, action: str, ref: str, value, grant) -> dict:
        if action not in ACT_OPS:
            return _fail(f"unknown action {action!r} (click, type, select)")
        target = self.refs.get(ref)
        if target is None:
            return _fail(f"unknown element {ref!r}: call browser_read first and use a ref from it")
        if action in ("type", "select") and not isinstance(value, str):
            return _fail(f"{action} needs a text value")
        if action == "type" and guard.typing_refused(target):
            self.audit.event(
                "browser.action",
                "refused",
                op=action,
                role=target.get("role"),
                name=target.get("name"),
                reason="password or code field",
            )
            return _fail(
                "refused: the agent never types passwords or one-time codes; call browser_takeover"
                " with reason 'login'",
                needs_human="login",
            )
        info = self.driver.info()
        page = {
            "site_path": A.safe_url(info.get("url", "")).split("://", 1)[-1],
            "card_fields": info.get("card_fields"),
            "url": info.get("url", ""),
            "title": info.get("title", ""),
        }
        needs = self.gate(self.spec.person, self.spec.scope, self.spec.task_id, action, target, page, grant)
        if needs:
            self.audit.event("browser.gate", "refused", action_text=needs)
            return _fail(
                f"needs approval: {needs}. Ask Owner with kind approval and exactly this action.",
                needs_approval=needs,
            )
        if action == "click":
            self.driver.click(ref, ACTION_S)
        elif action == "type":
            self.driver.type(ref, value, ACTION_S)
        else:
            self.driver.select(ref, value, ACTION_S)
        self.audit.event(
            "browser.action",
            op=action,
            role=target.get("role"),
            name=target.get("name"),
            field=target.get("name") if action != "click" else None,
            length=len(value) if isinstance(value, str) else None,
        )
        self.refs = {}
        info, hit = self._state()
        return _ok(
            f"{action} done" + self._human_note(hit),
            url=info.get("url", ""),
            title=info.get("title", ""),
            needs_human=hit,
        )

    def op_screenshot(self) -> dict:
        if self.shots >= MAX_SHOTS:
            return _fail(f"screenshot limit reached ({MAX_SHOTS} per task)")
        sub = str(self.spec.task_id) if self.spec.task_id is not None else "adhoc"
        key = self.spec.person if not self.spec.throwaway else "throwaway"
        d = paths.private_dir(paths.shots_dir(self.home) / key / sub)
        self.shots += 1
        p = d / f"shot-{int(self.clock())}-{self.shots:02d}.png"
        self.driver.screenshot(p)
        self.audit.event("browser.screenshot", n=self.shots)
        return _ok(f"screenshot saved: {p}", path=str(p))

    def op_wait(self, seconds) -> dict:
        try:
            s = float(seconds)
        except (TypeError, ValueError):
            return _fail("wait needs seconds (at most 20)")
        s = max(0.0, min(WAIT_MAX_S, s))
        self.driver.wait(s)
        return _ok(f"waited {s:g} s")

    def op_park(self, until) -> dict:
        """B2: keep the host while a takeover Ask is live (never past the deadline)."""
        try:
            u = float(until)
        except (TypeError, ValueError):
            return _fail("park needs until (epoch seconds)")
        self.parked_until = min(u, self.spec.deadline)
        return _ok("parked", parked_until=self.parked_until)


# ---- process side -------------------------------------------------------------------------------------


def pid_info(host: Host) -> dict:
    s = host.spec
    return {
        "pid": os.getpid(),
        "task_id": s.task_id,
        "person": s.person,
        "scope": s.scope,
        "throwaway": s.throwaway,
        "profile_dir": s.profile_dir,
        "deadline": s.deadline,
        "started": s.started,
        "ports": host.ports,
        "session_id": host.session_id,
        "parked_until": host.parked_until,
    }


def write_json(path: Path, body: dict) -> None:
    tmp = Path(str(path) + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(body, f, sort_keys=True)
    os.replace(tmp, path)


def kill_descendants(sig=signal.SIGKILL) -> None:
    t = memory.tree(os.getpid()) or []
    for pid, _kb in t:
        if pid != os.getpid():
            try:
                os.kill(pid, sig)
            except OSError:
                pass


def _reap_children(grace_s: float = 3.0) -> None:
    """After the browser closed: nothing of ours may outlive the host (a crashpad handler or a
    helper still exiting). SIGTERM what is left, SIGKILL after the grace time."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < grace_s:
        left = [p for p, _ in (memory.tree(os.getpid()) or []) if p != os.getpid()]
        if not left:
            return
        time.sleep(0.2)
    kill_descendants(signal.SIGTERM)
    time.sleep(0.5)
    kill_descendants(signal.SIGKILL)


def _memory_thread(host: Host, stop: threading.Event) -> None:
    while not stop.wait(memory.SAMPLE_S):
        rss = memory.tree_rss_kb(os.getpid())
        act = host.memory_step(time.time(), rss, memory.pressure_now())
        if act == "close":
            kill_descendants()  # immediate: an op may be running on the main thread
            return


def _respond_503(sock: socket.socket) -> None:
    try:
        conn, _ = sock.accept()
    except OSError:
        return
    try:
        conn.settimeout(2)
        conn.sendall(
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 21\r\nConnection: close\r\n\r\n"
            b"viewer not available\n"
        )
    except OSError:
        pass
    finally:
        conn.close()


def _serve_one(host: Host, conn: socket.socket) -> None:
    conn.settimeout(5)
    buf = b""
    try:
        while b"\n" not in buf and len(buf) < 65536:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        req = json.loads(buf.split(b"\n", 1)[0] or b"null")
    except (OSError, ValueError):
        req = None
    resp = host.handle(req)
    host.drain()
    try:
        conn.settimeout(10)
        conn.sendall(json.dumps(resp).encode() + b"\n")
    except OSError:
        pass


def serve(
    host: Host, usock: socket.socket, viewer_sock: socket.socket | None, pidfile: Path, stop: threading.Event
) -> str:
    """The main loop: ops one at a time, timers and memory checks between them."""
    socks = [usock] + ([viewer_sock] if viewer_sock is not None else [])
    last_parked = host.parked_until
    while not stop.is_set():
        reason = host.due()
        if reason:
            return reason
        try:
            r, _, _ = select.select(socks, [], [], 1.0)
        except (OSError, ValueError):
            return "error"
        for s in r:
            if s is usock:
                try:
                    conn, _ = usock.accept()
                except OSError:
                    continue
                with conn:
                    _serve_one(host, conn)
            else:
                _respond_503(s)
        host.drain()
        if host.parked_until != last_parked:
            last_parked = host.parked_until
            write_json(pidfile, pid_info(host))
    return "reaper"


def _result(spec: Spec, ok: bool, text: str, **data) -> None:
    if spec.result_path:
        try:
            write_json(Path(spec.result_path), {"ok": ok, "text": text, "data": data})
        except OSError:
            pass


def main(
    argv: list[str] | None = None,
    *,
    driver_factory=None,
    port_run=ports.run_cmd,
    binder=ports.bind_loopback,
    reap_children=True,
) -> int:
    ap = argparse.ArgumentParser(prog="agent_harbor.browser.host")
    ap.add_argument("--spec", required=True)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    spec_path = Path(a.spec)
    try:
        spec = Spec.from_dict(json.loads(spec_path.read_text(encoding="utf-8")))
    finally:
        try:
            spec_path.unlink()
        except OSError:
            pass
    home = Path(spec.home)
    rdir = paths.private_dir(paths.run_dir(home))
    pidfile, sockpath = rdir / "host.pid", rdir / "host.sock"
    audit = A.Audit(home, actor=spec.caller, person=spec.person, scope=spec.scope, task_id=spec.task_id)

    # 1. port safety 6.1, then 2. the bind as the last check
    pfile = paths.ports_file(home)
    cfg = ports.load_config(pfile)
    pc = ports.check(cfg, port_run)
    vsock = None
    backend = None
    if pc.ok:
        vsock, backend = ports.bind_first(pc.backend_candidates, cfg.deny, binder, pc.taken)
    audit.event(
        "browser.port",
        "ok" if vsock is not None else "refused",
        https=pc.https,
        backend=backend,
        taken={str(k): v for k, v in pc.taken.items()},
    )
    if vsock is None:
        reason = pc.reason if not pc.ok else "not now: no free port"
        if spec.throwaway:
            profiles.remove_throwaway(home, Path(spec.profile_dir))
        _result(spec, False, reason, taken={str(k): v for k, v in pc.taken.items()})
        return 3
    try:
        try:  # the coordinator never runs tailscale (Rule 1): it reads the host name from this file
            vhost = ports.serve_host(port_run)
        except Exception:  # noqa: BLE001
            vhost = None
        ports.record(pfile, cfg, https=pc.https, backend=backend, taken=pc.taken, host=vhost)
    except OSError as e:
        log.warning("browser-ports.json not written: %s", e)
    line = ports.repoint(pc, pc.https, backend, port_run) if pc.https is not None else ""
    log.info("ports https %s backend %s; %s", pc.https, backend, line)

    if driver_factory is None:
        from agent_harbor.browser.driver import PlaywrightDriver as driver_factory  # noqa: N813
    host = Host(spec, driver_factory(), audit=audit)
    host.ports = {"https": pc.https, "backend": backend}
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        host.launch()
    except Exception as e:  # noqa: BLE001
        vsock.close()
        host.shutdown("error")
        _result(spec, False, f"browser did not start: {type(e).__name__}: {str(e)[:200]}")
        return 4
    try:
        sockpath.unlink()
    except FileNotFoundError:
        pass
    usock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        usock.bind(str(sockpath))
    finally:
        os.umask(old)
    os.chmod(sockpath, 0o600)
    usock.listen(4)
    write_json(pidfile, pid_info(host))
    viewer_attached = False
    try:
        import importlib

        viewer = importlib.import_module("agent_harbor.browser.viewer")  # B3 (0111)
        if callable(getattr(viewer, "attach", None)):
            viewer.attach(host, vsock)
            viewer_attached = True
    except ModuleNotFoundError:
        pass
    mt = threading.Thread(target=_memory_thread, args=(host, stop), daemon=True, name="browser-memory")
    mt.start()
    _result(spec, True, "ready", session_id=host.session_id, ports=host.ports)
    reason = "error"
    try:
        reason = serve(host, usock, None if viewer_attached else vsock, pidfile, stop)
    finally:
        stop.set()
        host.shutdown(reason)
        if reap_children:  # tests run main() inside pytest: never signal the test runner's children
            _reap_children()
        for s in (usock, vsock):
            try:
                s.close()
            except OSError:
                pass
        for p in (sockpath, pidfile):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
    log.info("browser host closed: %s", reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
