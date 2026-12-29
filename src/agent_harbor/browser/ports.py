"""Port safety (the design notes; task 0107 B1): the browser never binds,
proxies or reconfigures a port that something else uses, and never stops, restarts or moves the
other service. It must never disturb another program.

Two ports per host run:
- the tailnet HTTPS port tailscaled serves our `/browser` entry on (first 8443), and
- the local backend port the host binds on 127.0.0.1 (first 8747).

Read-only check, run before `tailscale serve` is configured and at every host launch:
`lsof -nP -iTCP:<port> -sTCP:LISTEN` (any listener = taken) plus `tailscale serve status --json`
(a mapping that is not our `/browser` entry = taken). The only listener allowed on our own tailnet
port is tailscaled serving our own entry. Ports on the deny list are never chosen, even when the
live check shows them free. Lists are fixed (config, never a random or scanned port); the first
free port wins and the choice is recorded in `~/agent-harbor/config/browser-ports.json`. The bind
is the last check: a failed bind counts as taken and the next port is tried (`lsof` has a race
window). All ports of a list taken: "not now: no free port", nothing bound, no serve command.

Never `serve reset`; only our own `/browser` entry is ever changed (`serve_argv` / `serve_off_argv`
refuse anything else). A check that cannot run (timeout, missing binary, unreadable output) fails
closed: the port counts as taken.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent_harbor import tailscale_cli

LSOF = "/usr/sbin/lsof"
# Preferred CLI; the one actually run is tailscale_bin() (shared fallback list, task 0121).
TAILSCALE = tailscale_cli.APP_CLI
SERVE_PATH = "/browser"
TIMEOUT_S = 5.0
SERVE_TIMEOUT_S = 15.0

# Ports other local programs commonly use, Agent Harbor's own, and 443 (design 6.1).
DENY = frozenset({80, 443, 3000, 8123, 8740, 8745, 8746, 8787, 11434})
HTTPS_PORTS = (8443, 8444, 8445)
BACKEND_PORTS = (8747, 8748, 8749)
# lsof COMMAND names of tailscaled on macOS (standalone app, its network extension, open source)
_TAILSCALED = ("tailscale", "ipnextens", "io.tailsc")

Runner = Callable[[list, float], "tuple[int | None, str]"]
Binder = Callable[[str, int], socket.socket]


def tailscale_bin() -> str:
    """The Tailscale CLI to run: the first existing path of the shared list, else the preferred
    path (so a failure message names what was tried)."""
    return tailscale_cli.resolve() or TAILSCALE


def run_cmd(argv: list, timeout: float) -> tuple[int | None, str]:
    """(exit code, stdout). None as the code: the command did not run or timed out.
    The Tailscale CLI gets TAILSCALE_BE_CLI=1: under launchd (the worker LaunchAgent) the app
    binary otherwise tries to start the GUI and fails (0119 deploy: "serve status could not be
    read" from the worker while the same command answered over SSH)."""
    argv = [str(a) for a in argv]
    try:
        p = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            env=tailscale_cli.env() if argv and tailscale_cli.is_tailscale(argv[0]) else None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return p.returncode, p.stdout or ""


# ---- config (browser-ports.json) --------------------------------------------------------------------


@dataclass(frozen=True)
class PortConfig:
    https: tuple[int, ...] = HTTPS_PORTS
    backend: tuple[int, ...] = BACKEND_PORTS
    deny: frozenset[int] = DENY


def _ports(v, default: tuple[int, ...]) -> tuple[int, ...]:
    if not isinstance(v, list) or not v or len(v) > 5:
        return default
    out = []
    for x in v:
        if not isinstance(x, int) or isinstance(x, bool) or not 1024 <= x <= 65535:
            return default
        out.append(x)
    return tuple(out)


def load_config(path: Path) -> PortConfig:
    """The fixed lists from the file (defaults when missing or malformed). The deny list in the
    file can only ADD ports: the built-in DENY always applies."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    extra = data.get("deny")
    deny = set(DENY)
    if isinstance(extra, list):
        deny |= {x for x in extra if isinstance(x, int) and not isinstance(x, bool)}
    return PortConfig(
        _ports(data.get("https"), HTTPS_PORTS), _ports(data.get("backend"), BACKEND_PORTS), frozenset(deny)
    )


def recorded(path: Path) -> dict:
    """browser/paths.recorded (one definition, coordinator-safe)."""
    from agent_harbor.browser import paths

    return paths.recorded(path)


def record(
    path: Path,
    cfg: PortConfig,
    *,
    https: int | None,
    backend: int | None,
    taken: dict,
    now: datetime | None = None,
    host: str | None = None,
) -> None:
    """Atomic write (temp file in the same dir, 0600, rename) of the lists and the choice."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = {
        "https": list(cfg.https),
        "backend": list(cfg.backend),
        "deny": sorted(cfg.deny),
        "chosen": {
            "https": https,
            "backend": backend,
            "at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "taken": {str(k): v for k, v in sorted(taken.items())},
    }
    if host:
        body["chosen"]["host"] = host  # our /browser serve entry's tailnet name (the coordinator reads it)
    fd, tmp = tempfile.mkstemp(prefix=".browser-ports.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(body, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- live checks ------------------------------------------------------------------------------------


def listeners(port: int, run: Runner = run_cmd) -> list[str] | None:
    """COMMAND names listening on TCP <port> ([] = free), None = the check failed (fail closed)."""
    rc, out = run([LSOF, "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN"], TIMEOUT_S)
    if rc is None:
        return None
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return [] if rc in (0, 1) else None
    names = []
    for ln in lines:
        if ln.startswith("COMMAND"):
            continue
        names.append(ln.split()[0])
    return names


@dataclass(frozen=True)
class Mapping:
    port: int  # tailnet port
    path: str | None  # web handler path, None for a TCP forward
    target: str  # proxy URL, "tcp://host:port", or "static"

    def ours(self, backend_ports: Iterable[int]) -> bool:
        if self.path != SERVE_PATH:
            return False
        m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/browser/?", self.target)
        return bool(m) and int(m.group(1)) in set(backend_ports)

    def backend_port(self) -> int | None:
        """The local port a mapping proxies or forwards to (None for static content)."""
        m = re.match(
            r"^(?:https?://|tcp://)?(?:127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0)?:(\d+)", self.target
        )
        return int(m.group(1)) if m else None


@dataclass(frozen=True)
class ServeStatus:
    mappings: tuple[Mapping, ...] = ()
    funnel: tuple[str, ...] = ()  # host:port entries with Funnel on (must stay empty)


def parse_serve(out: str) -> ServeStatus | None:
    """`tailscale serve status --json` -> ServeStatus; None when it cannot be read."""
    s = (out or "").strip()
    if not s or s.lower().startswith("no serve config"):
        return ServeStatus()
    try:
        data = json.loads(s)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    maps: list[Mapping] = []
    tcp = data.get("TCP") or {}
    web = data.get("Web") or {}
    if not isinstance(tcp, dict) or not isinstance(web, dict):
        return None
    for port, h in tcp.items():
        if not str(port).isdigit():
            return None
        if isinstance(h, dict) and h.get("TCPForward"):
            maps.append(Mapping(int(port), None, "tcp://" + str(h["TCPForward"])))
    for hostport, conf in web.items():
        port = str(hostport).rsplit(":", 1)[-1]
        if not port.isdigit() or not isinstance(conf, dict):
            return None
        for path, handler in (conf.get("Handlers") or {}).items():
            target = "static"
            if isinstance(handler, dict) and handler.get("Proxy"):
                target = str(handler["Proxy"])
            maps.append(Mapping(int(port), str(path), target))
    funnel = tuple(sorted(k for k, v in (data.get("AllowFunnel") or {}).items() if v))
    return ServeStatus(tuple(maps), funnel)


_HOSTNAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def serve_host(run: Runner = run_cmd) -> str | None:
    """The tailnet host name of our /browser serve entry, from `tailscale serve status --json`.
    Browser host side only (it records it in browser-ports.json for the coordinator)."""
    rc, out = run([tailscale_bin(), "serve", "status", "--json"], TIMEOUT_S)
    if rc != 0 or not out:
        return None
    try:
        web = (json.loads(out) or {}).get("Web") or {}
    except ValueError:
        return None
    for hostport, conf in web.items() if isinstance(web, dict) else ():
        h = str(hostport).rsplit(":", 1)[0].lower().rstrip(".")
        handlers = (conf or {}).get("Handlers") if isinstance(conf, dict) else None
        if isinstance(handlers, dict) and SERVE_PATH in handlers and _HOSTNAME.match(h):
            return h
    return None


def serve_status(run: Runner = run_cmd) -> ServeStatus | None:
    return serve_status_detail(run)[0]


def serve_status_detail(run: Runner = run_cmd) -> tuple[ServeStatus | None, str]:
    """(status, why not). `why` names the binary tried and what went wrong, for the check line."""
    cli = tailscale_bin()
    rc, out = run([cli, "serve", "status", "--json"], TIMEOUT_S)
    if rc is None:
        if not os.path.exists(cli):
            return None, f"no Tailscale CLI found (tried {', '.join(tailscale_cli.CANDIDATES)})"
        return None, f"{cli} did not run or timed out after {TIMEOUT_S:g} s"
    if rc != 0:
        return None, f"{cli} exited {rc}"
    st = parse_serve(out)
    if st is None:
        return None, f"{cli} output was not serve status JSON"
    return st, ""


def _is_tailscaled(name: str) -> bool:
    n = name.lower()
    return any(n.startswith(t) for t in _TAILSCALED)


@dataclass
class PortCheck:
    ok: bool
    reason: str = ""
    https: int | None = None
    backend_candidates: list[int] = field(default_factory=list)
    taken: dict[int, str] = field(default_factory=dict)  # port -> why (process name, mapping, deny)
    ours: Mapping | None = None  # our current /browser entry, if any
    serve: ServeStatus | None = None


def check(cfg: PortConfig | None = None, run: Runner = run_cmd) -> PortCheck:
    """The read-only 6.1 check. ok False: "not now: no free port" or "port check failed: ..."."""
    cfg = cfg or PortConfig()
    st, why = serve_status_detail(run)
    if st is None:
        return PortCheck(False, f"port check failed: tailscale serve status could not be read ({why})")
    pc = PortCheck(True, serve=st)
    mine = [m for m in st.mappings if m.ours(cfg.backend)]
    pc.ours = mine[0] if mine else None
    others = [m for m in st.mappings if not m.ours(cfg.backend)]
    for p in cfg.https:
        if p in cfg.deny:
            pc.taken[p] = "deny list"
            continue
        o = [m for m in others if m.port == p]
        if o:
            pc.taken[p] = f"serve mapping {o[0].path or 'tcp'} -> {o[0].target}"
            continue
        names = listeners(p, run)
        if names is None:
            pc.taken[p] = "lsof failed"
            continue
        ours_here = any(m.port == p for m in mine)
        if names and not (ours_here and all(_is_tailscaled(n) for n in names)):
            pc.taken[p] = "listener " + ",".join(sorted(set(names)))
            continue
        pc.https = p
        break
    for p in cfg.backend:
        if p in cfg.deny:
            pc.taken[p] = "deny list"
            continue
        o = [m for m in others if m.backend_port() == p]
        if o:
            pc.taken[p] = f"serve mapping on {o[0].port} proxies to it"
            continue
        names = listeners(p, run)
        if names is None:
            pc.taken[p] = "lsof failed"
            continue
        if names:
            pc.taken[p] = "listener " + ",".join(sorted(set(names)))
            continue
        pc.backend_candidates.append(p)
    if pc.https is None or not pc.backend_candidates:
        pc.ok = False
        pc.reason = "not now: no free port"
    return pc


def bind_loopback(host: str, port: int) -> socket.socket:
    """Bind 127.0.0.1:<port> plainly: no SO_REUSEADDR / SO_REUSEPORT, so a port in use fails."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, int(port)))
        s.listen(8)
    except OSError:
        s.close()
        raise
    return s


def bind_first(
    candidates: Iterable[int],
    deny: Iterable[int] = DENY,
    binder: Binder = bind_loopback,
    taken: dict | None = None,
) -> tuple[socket.socket | None, int | None]:
    """The bind is the last check: the first candidate that binds wins; a failed bind counts as
    taken (recorded in `taken`) and the next one is tried. Never binds a deny-list port."""
    deny = set(deny)
    for p in candidates:
        if p in deny:
            if taken is not None:
                taken[p] = "deny list"
            continue
        try:
            return binder("127.0.0.1", p), p
        except OSError as e:
            if taken is not None:
                taken[p] = f"bind failed ({e.errno})"
    return None, None


# ---- our own serve entry -----------------------------------------------------------------------------


def _own_only(argv: list[str]) -> list[str]:
    if "reset" in argv or any(a.startswith("--https=") and int(a.split("=", 1)[1]) in DENY for a in argv):
        raise ValueError("refused: serve reset or a deny-list port")
    if SERVE_PATH not in argv:
        raise ValueError("refused: only our own /browser entry is ever changed")
    return argv


def serve_argv(https: int, backend: int) -> list[str]:
    """The one serve command of design 6, for the given ports."""
    return _own_only(
        [
            tailscale_bin(),
            "serve",
            "--bg",
            f"--https={int(https)}",
            "--set-path",
            SERVE_PATH,
            f"http://127.0.0.1:{int(backend)}{SERVE_PATH}",
        ]
    )


def serve_off_argv(https: int) -> list[str]:
    """Turn off only our own entry on <https> (rollback; never `serve reset`)."""
    return _own_only([tailscale_bin(), "serve", f"--https={int(https)}", "--set-path", SERVE_PATH, "off"])


def repoint(pc: PortCheck, https: int, backend: int, run: Runner = run_cmd) -> str:
    """At launch: if our existing entry points elsewhere, move ONLY it to the chosen ports. With no
    entry of ours nothing is configured here (the first configuration is the deploy step,
    `python -m agent_harbor.browser serve`). Returns a short line for the log/audit."""
    cur = pc.ours
    if cur is None:
        return "no /browser entry (viewer not configured)"
    if cur.port == https and cur.backend_port() == backend:
        return f"/browser entry on {https} -> {backend} unchanged"
    rc, _ = run(serve_argv(https, backend), SERVE_TIMEOUT_S)
    if rc != 0:
        return f"re-pointing /browser to {https} -> {backend} failed (rc {rc})"
    if cur.port != https:
        run(serve_off_argv(cur.port), SERVE_TIMEOUT_S)
    return f"/browser entry moved to {https} -> {backend}"


def configure(path: Path, run: Runner = run_cmd, binder: Binder = bind_loopback) -> tuple[bool, str]:
    """Deploy step (design 13 step 6, handoff 14 step 3): the 6.1 check, then our serve entry on the
    first free ports, recorded. Nothing is run when any list is exhausted. The backend port is
    test-bound once (and released) so the recorded port is really free right now."""
    cfg = load_config(path)
    pc = check(cfg, run)
    if not pc.ok:
        return False, pc.reason + _taken_text(pc.taken)
    sock, backend = bind_first(pc.backend_candidates, cfg.deny, binder, pc.taken)
    if sock is None:
        return False, "not now: no free port" + _taken_text(pc.taken)
    sock.close()
    assert pc.https is not None and backend is not None
    if pc.ours is not None and pc.ours.port == pc.https and pc.ours.backend_port() == backend:
        record(path, cfg, https=pc.https, backend=backend, taken=pc.taken)
        return True, f"/browser already served on {pc.https} -> 127.0.0.1:{backend}"
    rc, _ = run(serve_argv(pc.https, backend), SERVE_TIMEOUT_S)
    if rc != 0:
        return False, f"tailscale serve failed (rc {rc}); nothing else changed"
    if pc.ours is not None and pc.ours.port != pc.https:
        run(serve_off_argv(pc.ours.port), SERVE_TIMEOUT_S)
    record(path, cfg, https=pc.https, backend=backend, taken=pc.taken)
    return True, f"/browser served on {pc.https} -> 127.0.0.1:{backend}" + _taken_text(pc.taken)


def _taken_text(taken: dict) -> str:
    if not taken:
        return ""
    return " (taken: " + "; ".join(f"{p} {why}" for p, why in sorted(taken.items())) + ")"
