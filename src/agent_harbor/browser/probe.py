"""`agent-harbor awareness preview browser_probe` (handoff 2026-10-29 sections 5 item 4, 11, 15;
design 13 step 1, automatic part; task 0107 B1).

Runs inside the worker LaunchAgent (the TCC-safe context; never over SSH): checks Playwright and
Chromium under the app dir, runs the 6.1 port check for real (read-only), launches the browser
through the normal path (memory gate, ports, one-at-a-time lock) with a THROWAWAY profile, opens 3
public sites and measures the RSS of the Chromium tree after each, records the launch flags
(mock keychain), closes, and checks that the host and its profile are gone. No model, no cost.
The report goes to the preview file only. First line "browser_probe: PASS" or
"browser_probe: FAIL (...)"; on FAIL the deploy keeps the `browser` switch false and says so.
"""

from __future__ import annotations

import time

from agent_harbor.browser import api, driver, launcher, memory, paths, ports

SITES = ("https://example.com/", "https://www.wikipedia.org/", "https://www.gnu.org/")
CLOSE_WAIT_S = 15.0


def _cmdlines(root: int) -> list[str]:
    t = memory.tree(root) or []
    out = []
    for pid, _kb in t:
        rc, cmd = ports.run_cmd([memory.PS, "-o", "command=", "-p", str(pid)], memory.TIMEOUT_S)
        if rc == 0 and cmd.strip():
            out.append(cmd.strip())
    return out


def run(cfg, eng: dict, tick=lambda: True) -> dict:
    lines: list[str] = []
    fails: list[str] = []
    person = str(eng.get("person") or "")
    scope = str(eng.get("scope") or "")
    task_id = eng.get("task_id") if isinstance(eng.get("task_id"), int) else None
    home = paths.home()

    def add(ok: bool, what: str) -> None:
        lines.append(("PASS  " if ok else "FAIL  ") + what)
        if not ok:
            fails.append(what)

    off = api.switched_off()
    if off:
        return {"text": f"browser_probe: FAIL ({off}); nothing was run", "model_run": False}
    add(driver.playwright_installed(), "playwright in this venv (browser extra)")
    app = driver.chromium_present(paths.browsers_dir(home))
    add(
        app is not None,
        f"Chromium under {paths.browsers_dir(home)}" + (f": {app.name}" if app else " (missing)"),
    )
    if fails:  # nothing to launch: no port check either (it runs only where the browser can run)
        return {"text": _report(lines, fails), "model_run": False}
    pc = ports.check(ports.load_config(paths.ports_file(home)))
    add(
        pc.ok,
        f"port check 6.1: https {pc.https}, backend candidates {pc.backend_candidates}"
        + (f", {pc.reason}" if not pc.ok else "")
        + (f", taken {dict(sorted(pc.taken.items()))}" if pc.taken else ""),
    )
    if pc.serve is not None:
        lines.append(
            f"      serve: {[(m.port, m.path, m.target) for m in pc.serve.mappings] or 'none'}; "
            f"funnel {list(pc.serve.funnel) or 'none'}"
        )
    if fails:
        return {"text": _report(lines, fails), "model_run": False}

    peak = 0
    rss_lines = []
    try:
        for i, url in enumerate(SITES):
            if not tick():
                add(False, "stopped (lease lost)")
                break
            r = api.open(person, scope, url, task_id=task_id, throwaway=True, caller="browser_probe")
            if not r.ok:
                add(False, f"open {url}: {r.text}")
                break
            info = api.status() or {}
            if i == 0:
                lines.append(f"      ports used: {info.get('ports')}")
                cmds = _cmdlines(int(info["pid"])) if info.get("pid") else []
                mock = any("--use-mock-keychain" in c for c in cmds)
                lines.append(
                    f"      launch: --use-mock-keychain {'present' if mock else 'NOT seen'};"
                    f" {len(cmds)} processes"
                )
            rd = api.read(person, scope, task_id=task_id)
            kb = memory.tree_rss_kb(int(info["pid"])) if info.get("pid") else None
            peak = max(peak, kb or 0)
            rss_lines.append(
                f"{url} {(kb or 0) // 1024} MB, text {len(str(rd.data.get('text') or ''))} chars"
            )
            add(rd.ok, f"read {url}")
        lines += ["      RSS " + x for x in rss_lines]
        add(
            0 < peak <= memory.BUDGET_KB, f"peak RSS {peak // 1024} MB (budget {memory.BUDGET_KB // 1024} MB)"
        )
    finally:
        c = api.close(person, scope, task_id=task_id, reason="done")
        t0 = time.monotonic()
        while api.status() is not None and time.monotonic() - t0 < CLOSE_WAIT_S:
            time.sleep(0.25)
        gone = api.status() is None and launcher.read_pid(home) is None
        add(c.ok and gone, "closed; no host left running")
        left = (
            [d.name for d in paths.throwaway_dir(home).glob("*")]
            if paths.throwaway_dir(home).is_dir()
            else []
        )
        add(not left, "throwaway profile deleted" + (f" (left: {left})" if left else ""))
    return {"text": _report(lines, fails), "model_run": False}


def _report(lines: list[str], fails: list[str]) -> str:
    head = (
        "browser_probe: PASS"
        if not fails
        else f"browser_probe: FAIL ({fails[0]}); keep the browser switch off"
    )
    return "\n".join([head, *lines])
