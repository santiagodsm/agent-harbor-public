"""`python -m agent_harbor.browser check|serve|reap` (task 0107 B1; design 6.1, 11, 13 step 6).

check  read-only health lines for install-mini.sh and the night health script: Playwright in this
       venv, Chromium under <home>/browsers (never ~/Library/Caches), profiles on the internal
       disk, the 6.1 port check run once with its result, serve shows only our /browser entry,
       Funnel empty, nothing on 443, no host older than 60 minutes, profile sizes. Never launches
       Chromium (safe over SSH). Exit 1 only on a FAIL line; WARN lines do not fail.
serve  the deploy step (handoff 14 step 3): the port check, then our one serve entry on the first
       free ports, recorded in browser-ports.json. Nothing else is touched; never `serve reset`.
reap   the worker reaper once (stale or past-deadline host, leftover throwaway profiles, old shots).
"""

from __future__ import annotations

import sys
import time

from agent_harbor.browser import driver, launcher, memory, paths, ports, profiles, reaper


def check_lines(home=None, run=ports.run_cmd, now: float | None = None) -> tuple[list[str], int]:
    home = home or paths.home()
    now = time.time() if now is None else now
    out: list[str] = []
    bad = 0

    def line(level: str, text: str) -> None:
        nonlocal bad
        out.append(f"{level:<5}browser: {text}")
        if level == "FAIL":
            bad = 1

    if driver.playwright_installed():
        try:
            from importlib.metadata import version

            v = version("playwright")
        except Exception:  # noqa: BLE001
            v = "?"
        line("OK", f"playwright {v} in this venv")
    else:
        line("FAIL", "playwright is not installed in this venv (browser extra)")
    b = paths.browsers_dir(home)
    app = driver.chromium_present(b)
    if app is None:
        line("FAIL", f"no Chromium under {b}")
    elif paths.on_external_volume(app) or "Library/Caches" in str(app):
        line("FAIL", f"Chromium outside the app dir: {app}")
    else:
        line("OK", f"Chromium {app.parent.parent.name} under {b}")
    pdir = paths.profiles_dir(home)
    if paths.on_external_volume(pdir):
        line("FAIL", f"profiles dir on an external volume: {pdir}")
    else:
        line("OK", f"profiles on the internal disk ({pdir})")
    cfg = ports.load_config(paths.ports_file(home))
    pc = ports.check(cfg, run)
    taken = "; ".join(f"{p} {w}" for p, w in sorted(pc.taken.items())) or "none"
    if pc.ok:
        line("OK", f"ports: https {pc.https}, backend {pc.backend_candidates[0]} (taken: {taken})")
    else:
        line("WARN", f"ports: {pc.reason} (taken: {taken}); the browser answers 'not now'")
    rec = ports.recorded(paths.ports_file(home))
    out.append(f"     browser: recorded ports {rec or 'none yet'}")
    if pc.serve is not None:
        others = [m for m in pc.serve.mappings if not m.ours(cfg.backend)]
        mine = [m for m in pc.serve.mappings if m.ours(cfg.backend)]
        if others:
            line(
                "WARN",
                "serve has other mappings: "
                + ", ".join(f"{m.port}{m.path or ''} -> {m.target}" for m in others),
            )
        line(
            "OK" if mine else "WARN",
            f"serve /browser entry: {[(m.port, m.target) for m in mine] or 'not configured'}",
        )
        line("OK" if not pc.serve.funnel else "FAIL", f"funnel: {list(pc.serve.funnel) or 'none'}")
    l443 = ports.listeners(443, run)
    line("OK" if l443 == [] else "WARN", f"443: {'free' if l443 == [] else l443}")
    for p in (rec.get("https"), rec.get("backend")):
        if isinstance(p, int) and p in ports.DENY:
            line("FAIL", f"recorded port {p} is on the deny list")
    info = launcher.read_pid(home)
    if info is None:
        line("OK", "no browser host running")
    else:
        age = (now - float(info.get("started") or now)) / 60
        live = launcher.alive(int(info["pid"]))
        rss = memory.tree_rss_kb(int(info["pid"]), run) if live else None
        lvl = "FAIL" if live and age > 60 else ("WARN" if not live else "OK")
        line(
            lvl,
            f"host pid {info['pid']} task {info.get('task_id')} age {age:.0f} min"
            f"{'' if live else ' (stale pid file)'}; RSS {(rss or 0) // 1024} MB",
        )
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if d.is_dir():
                mb = profiles.size_mb(d)
                line("WARN" if mb > profiles.WARN_MB else "OK", f"profile {d.name} {mb:.0f} MB")
    return out, bad


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "check"
    if cmd == "check":
        lines, bad = check_lines()
        print("\n".join(lines))
        return bad
    if cmd == "serve":
        ok, text = ports.configure(paths.ports_file(paths.home()))
        print(("OK   " if ok else "FAIL ") + "browser serve: " + text)
        return 0 if ok else 1
    if cmd == "reap":
        for ln in reaper.reap(at_start=False):
            print(ln)
        return 0
    print("usage: python -m agent_harbor.browser check|serve|reap", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
