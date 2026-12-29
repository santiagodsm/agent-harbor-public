"""Worker side of travel (task 0113 S2). Mini worker only, reached through worker/preview_runner.py
(lease mode "preview", kind `travel_scan`; travel.preview_run). Never raises.

One step does one `op` (lease args, set by the coordinator, never by a model):

- `scan`: mail through L1's `mail_store.search` (allowlisted accounts, travel senders and subject
  words, oldest first from the cursor in `travel_cursor`, archive folders too), a code pre-filter,
  then at most ONE restricted Sonnet session (engine/triage.build_command: no tools, empty MCP
  config, `--json-schema`; role `travel_extract`). The answer is checked against the mail text
  (travel_extract.check_items) before it is reported. With deliver "preview" (`agent-harbor
  awareness preview travel_scan`) the same run reports counts only and nothing is written.
- `status`: booked flights from 24 h before departure: airline mail subjects (headers only, code)
  and a public flight-status page through `browser.api` (open, read, close). While the browser is a
  stub every check records "browser not available yet" and the step ends quietly.
- `fare`: each fare watch due today, a public fare search page through `browser.api`; the lowest
  price only. Never books or pays: nothing is clicked or typed.
- `calendar_add`: after his [Add to calendar] tap, the trip's flights as events through the
  engine executor (harbor-mac `cal create`, the same idempotent ledger and harbor URL as every
  engine write), only when calendar writes are on.

Confirmation codes appear only inside `records` of a scan report (the coordinator stores them and
scrubs the step's result, travel.SCRUB_RESULT_KINDS). Log lines carry counts and reasons only.
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from agent_harbor import travel_extract as TX
from agent_harbor import travel_monitor as TM
from agent_harbor.awareness import models as M
from agent_harbor.claude_result import session_error

log = logging.getLogger("agent_harbor.travel_worker")

TIMEOUT_S = 240
SEARCH_BUDGET_S = 120  # all mail searches of one step
SEARCH_LIMIT = 50  # with_body: mail_store.SEARCH_BODY_MAX
STATUS_MAIL_DAYS = 2
BROWSER_TIMEOUT_S = 30
BROWSER_NA = "browser not available yet"
BROWSER_OFF = "browser switched off"  # 0117 I2 fix c: B1's real contract answers
BROWSER_BUSY = "browser busy"  # another task holds the one browser, or the memory/port gate said no
QUIET_STATES = (BROWSER_NA, BROWSER_OFF, BROWSER_BUSY)  # stop this run's page checks, quietly
OPS = ("scan", "status", "fare", "calendar_add")


def _out(body: dict, out: dict) -> dict:
    out["text"] = json.dumps(body, ensure_ascii=False, sort_keys=True, indent=1)
    return out


def run(
    cfg,
    eng: dict,
    tick=lambda: True,
    *,
    settings=None,
    session=None,
    search=None,
    browser=None,
    helper=None,
    now: float | None = None,
) -> dict:
    """travel.preview_run. `session`, `search`, `browser`, `helper` are test seams."""
    args = eng.get("args") if isinstance(eng.get("args"), dict) else {}
    op = args.get("op") or "scan"
    out = {"model_run": False, "model": None, "cost_usd": None}
    body: dict = {"travel": op, "preview": eng.get("deliver") == "preview"}
    data = eng.get("data") if isinstance(eng.get("data"), dict) else {}
    if data.get("skip"):
        body["skipped"] = str(data["skip"])[:200]
        return _out(body, out)
    if op not in OPS:
        body["skipped"] = "unknown travel step"
        return _out(body, out)
    try:
        if op == "scan":
            return _scan(cfg, eng, tick, data, body, out, settings, session, search, now)
        if op == "status":
            body.update(_status(eng, data, settings, search, browser, now))
        elif op == "fare":
            body.update(_fare(eng, data, browser))
        else:
            body.update(_calendar_add(data, settings, helper))
    except Exception as e:  # noqa: BLE001 - a failure is a reported outcome
        log.info("travel %s step failed: %s", op, type(e).__name__)
        body["skipped"] = f"{op} failed: {type(e).__name__}"
    return _out(body, out)


# ---- scan -------------------------------------------------------------------------------------------


def _settings(settings):
    if settings is not None:
        return settings
    from agent_harbor.worker import engine_email as E

    return E.EngineSettings.from_env()


def collect(person, scope, accounts, cursors: dict, *, since: float, search, mail_root, now: float):
    """Travel mail above each account's cursor, oldest first, code pre-filter. Returns (messages
    for the model, new cursors {account: {"last_rowid", "done"}}, stats)."""
    picked: list[dict] = []
    new: dict = {}
    stats = {"examined": 0, "matched": 0, "travel": 0, "timed_out": False}
    deadline = time.monotonic() + SEARCH_BUDGET_S
    for acct in sorted(accounts):
        cur = cursors.get(acct)
        cur = int(cur) if isinstance(cur, int) and not isinstance(cur, bool) else None
        done = False
        while len(picked) < TX.MAX_MESSAGES and time.monotonic() < deadline:
            r = search(
                person,
                scope,
                [acct],
                since=since,
                senders=TX.SENDERS,
                subject_words=TX.SUBJECT_WORDS,
                match="any",
                limit=SEARCH_LIMIT,
                cursor=cur,
                order="oldest",
                include_archive=True,
                with_body=True,
                mail_root=mail_root,
                now=now,
            )
            stats["examined"] += int(r.examined or 0)
            stats["matched"] += len(r.messages)
            stats["timed_out"] = stats["timed_out"] or bool(r.timed_out)
            last = cur
            full = False
            for m in r.messages:
                if TX.is_travel_mail(m.sender_address, m.subject):
                    if len(picked) >= TX.MAX_MESSAGES:
                        full = True
                        break
                    picked.append(
                        {
                            "message_id": m.message_id,
                            "subject": m.subject,
                            "sender": m.sender_address,
                            "received": datetime.fromtimestamp(m.date_received or 0, UTC).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            ),
                            "body": m.body_text or "",
                        }
                    )
                    stats["travel"] += 1
                last = max(last or 0, int(m.rowid))
            if full:
                cur = last  # the next step starts right after the last message included
                break
            if r.has_more and r.cursor is not None:
                cur = max(int(r.cursor), last or 0)
                if r.timed_out and not r.examined:
                    break
                continue
            cur, done = last, True
            break
        new[acct] = {"last_rowid": cur, "done": done}
    return picked, new, stats


def run_session(cfg, prompt: str, model: str, tick, s) -> tuple[dict, float | None]:
    """ONE restricted session (engine/triage.build_command: no tools, empty MCP config, schema)."""
    from agent_harbor.engine import triage as T
    from agent_harbor.worker import engine_email as E
    from agent_harbor.worker.runner_claude import _parse_output

    claude = getattr(cfg, "claude_bin", None) or "claude"
    cmd = T.build_command(claude, model, TX.SYSTEM_PROMPT, schema=TX.SCHEMA)
    root = Path(s.state_dir) / "tmp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cwd = Path(tempfile.mkdtemp(prefix="travel-", dir=root))
    try:
        code, out, err = E._invoke_triage(cmd, prompt, cwd, TIMEOUT_S, tick, 5.0)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if code is None:
        raise RuntimeError("lease lost")
    data = _parse_output(out or "")
    if data is None or code != 0 or data.get("is_error"):
        raise RuntimeError(session_error("travel session", data, code, None))
    cost = data.get("total_cost_usd")
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    ans = data.get("structured_output") or data.get("result")
    if isinstance(ans, str):
        try:
            ans = json.loads(ans)
        except ValueError:
            ans = {}
    return (ans if isinstance(ans, dict) else {}), cost


def _counts(records: list[dict]) -> dict:
    c = {"flights": 0, "segments": 0, "reservations": 0, "changes": 0, "cancellations": 0}
    for r in records:
        if r["kind"] == "flight":
            c["flights"] += 1
            c["segments"] += len(r["segments"])
        else:
            c["reservations"] += 1
        c["changes"] += r["action"] == "changed"
        c["cancellations"] += r["action"] == "cancelled"
    return c


def _scan(cfg, eng, tick, data, body, out, settings, session, search, now):
    from agent_harbor.connectors import mail_store as MS
    from agent_harbor.engine import probe_mail as P

    preview = body["preview"]
    s = _settings(settings)
    enabled, accounts = P.read_allowlist(s.allowlist)
    if not enabled or not accounts:
        body["skipped"] = "mail allowlist not enabled"
        return _out(body, out)
    now = time.time() if now is None else float(now)
    since = float(data.get("since") or now - 366 * 86400)
    since = max(since, now - MS.SEARCH_MAX_DAYS * 86400 + 3600)
    cursors = data.get("cursors") if isinstance(data.get("cursors"), dict) else {}
    try:
        picked, new, stats = collect(
            eng["person"],
            eng["scope"],
            accounts,
            cursors,
            since=since,
            search=search or MS.search,
            mail_root=s.mail_root,
            now=now,
        )
    except Exception as e:  # noqa: BLE001 - mail store busy, refused, timeout: reported, cursor kept
        log.info("travel scan: mail read failed: %s", type(e).__name__)
        body["skipped"] = f"mail read failed: {type(e).__name__}"
        return _out(body, out)
    body["stats"] = stats
    if not picked:
        if not preview:
            body["cursors"] = new
        body["records"] = []
        body["counts"] = _counts([])
        return _out(body, out)
    model = M.check_lease_model(eng.get("model"), "travel_extract")
    out.update(model=model, model_run=True)
    try:
        answer, cost = (session or run_session)(
            cfg, TX.build_prompt(picked, str(data.get("home_tz") or "")), model, tick, s
        )
    except Exception as e:  # noqa: BLE001
        log.info("travel scan: session failed: %s", type(e).__name__)
        body["skipped"] = f"session failed: {str(e)[:120]}"
        return _out(body, out)
    out["cost_usd"] = cost
    records, dropped = TX.check_items(answer, picked)
    body["counts"] = _counts(records)
    body["dropped"] = len(dropped)
    if preview:
        return _out(body, out)  # counts only: no codes, no names, no cursor
    body["records"] = protect_records(records, code_key(s))
    body["cursors"] = new
    return _out(body, out)


# ---- confirmation codes (0117 I2 fix b) -------------------------------------------------------------

CODE_KEY_FILE = "travel-code.key"


def code_key(settings) -> bytes:
    """The worker-only key for confirmation code tokens: <engine state dir>/travel-code.key, 0600,
    32 random bytes made on first use. Never in a lease, report, journal or log."""
    import os
    import secrets

    d = Path(getattr(settings, "state_dir", None) or Path.home() / "agent-harbor" / "run" / "engine")
    p = d / CODE_KEY_FILE
    try:
        b = p.read_bytes()
        if len(b) >= 32:
            return b[:32]
    except FileNotFoundError:
        pass
    d.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def _scrub_strings(v, codes):
    if isinstance(v, str):
        return TX.scrub(v, codes)
    if isinstance(v, dict):
        return {k: _scrub_strings(x, codes) for k, x in v.items()}
    if isinstance(v, list):
        return [_scrub_strings(x, codes) for x in v]
    return v


def protect_records(records: list[dict], key: bytes) -> list[dict]:
    """Records as the worker reports them: the code as a token, and any copy of it in another field
    (a name, an address, the cancellation terms) masked."""
    out = []
    for r in records:
        code = str(r.get("confirmation") or "")
        rec = _scrub_strings({k: v for k, v in r.items() if k != "confirmation"}, [code])
        rec["confirmation"] = TX.protect(code, key)
        out.append(rec)
    return out


# ---- browser helpers --------------------------------------------------------------------------------


def _browser(browser):
    if browser is not None:
        return browser
    from agent_harbor.browser import api

    return api


def read_page(br, person: str, scope: str, url: str) -> tuple[str | None, str]:
    """(page text, state). state: 'ok', one of QUIET_STATES, 'refused', 'needs_human', 'error'.
    Read-only: open + read + close in a throwaway profile (no logins, downloads blocked, deleted
    after); never act. Closes whatever this call may have started; never another task's browser."""
    opened = False
    try:
        r = br.open(person, scope, url, task_id=None, throwaway=True, timeout_s=BROWSER_TIMEOUT_S)
        if not getattr(r, "available", True):
            return None, BROWSER_NA
        if not r.ok:
            data = r.data if isinstance(r.data, dict) else {}
            text = str(r.text or "")
            if data.get("off"):
                return None, BROWSER_OFF
            if data.get("busy") or text.startswith(("not now", "busy", "refused: the browser is in use")):
                return None, BROWSER_BUSY
            if data.get("refused") or text.startswith("refused"):
                return None, "refused"
            opened = True  # the host may have started for this call: close it
            return None, "error"
        opened = True
        if (r.data or {}).get("needs_human"):
            return None, "needs_human"  # a CAPTCHA or login page: never solved here
        page = br.read(person, scope, task_id=None)
        if not getattr(page, "available", True) or not page.ok:
            return None, "error"
        return str((page.data or {}).get("text") or "")[:20000], "ok"
    except Exception as e:  # noqa: BLE001
        log.info("travel: page read failed: %s", type(e).__name__)
        return None, "error"
    finally:
        if opened:
            try:
                br.close(person, scope, task_id=None, reason="done")
            except Exception:  # noqa: BLE001
                pass


def _status(eng, data, settings, search, browser, now) -> dict:
    from agent_harbor.connectors import mail_store as MS
    from agent_harbor.engine import probe_mail as P

    person, scope = eng["person"], eng["scope"]
    now = time.time() if now is None else float(now)
    s = _settings(settings)
    enabled, accounts = P.read_allowlist(s.allowlist)
    br = _browser(browser)
    browser_state = None
    out: dict = {}
    for seg in (data.get("segments") or [])[:20]:
        if not isinstance(seg, dict):
            continue
        sid = str(seg.get("id"))
        carrier, number = str(seg.get("carrier") or ""), str(seg.get("number") or "")
        res: dict = {"mail": None, "page": None}
        if enabled and accounts and carrier and number:
            try:
                r = (search or MS.search)(
                    person,
                    scope,
                    sorted(accounts),
                    since=now - STATUS_MAIL_DAYS * 86400,
                    subject_words=[f"{carrier}{number}", f"{carrier} {number}"],
                    match="any",
                    limit=20,
                    order="newest",
                    mail_root=s.mail_root,
                    now=now,
                    timeout=15.0,
                )
                for m in r.messages:  # newest first: the latest airline word wins
                    st = TM.parse_status(m.subject)
                    if st["status"] or st["gate"]:
                        res["mail"] = st
                        break
            except Exception as e:  # noqa: BLE001
                log.info("travel status: mail check failed: %s", type(e).__name__)
        if browser_state not in QUIET_STATES and carrier and number:
            text, state = read_page(br, person, scope, TM.status_url(carrier, number))
            browser_state = state
            if text is not None:
                res["page"] = TM.parse_status(text)
            res["browser"] = state
        else:
            res["browser"] = browser_state or "skipped"
        out[sid] = res
    return {"statuses": out, "browser": browser_state}


def _fare(eng, data, browser) -> dict:
    person, scope = eng["person"], eng["scope"]
    br = _browser(browser)
    out: dict = {}
    state = None
    for w in (data.get("watches") or [])[:20]:
        if not isinstance(w, dict):
            continue
        if state in QUIET_STATES:
            out[str(w.get("id"))] = {"price": None, "browser": state}
            continue
        url = TM.fare_url(w)
        text, state = read_page(br, person, scope, url)
        out[str(w.get("id"))] = {
            "price": TM.lowest_price(text) if text is not None else None,
            "currency": w.get("currency") or "USD",
            "host": urlsplit(url).hostname,
            "browser": state,
        }
    return {"fares": out, "browser": state}


def _calendar_add(data, settings, helper) -> dict:
    """His approved [Add to calendar]: one event per flight, through the engine executor."""
    from agent_harbor.awareness import access
    from agent_harbor.engine import executor as X

    s = _settings(settings)
    if not X.read_connector_switch(s.connectors).get("calendar"):
        return {"effects": [], "skipped": "calendar writes are off (switch)"}
    if not access.current().write("calendar"):
        return {"effects": [], "skipped": "calendar writes are off (setting access.calendar.write)"}
    decisions = []
    for ev in (data.get("events") or [])[:12]:
        if not isinstance(ev, dict) or not ev.get("key"):
            continue
        decisions.append(
            X.Decision(
                type="calendar_event",
                item_key=None,
                message_id=None,
                level="tell",
                reason="travel: approved by his tap",
                target="calendar:default",
                payload={
                    "title": str(ev.get("title") or "")[:200],
                    "start": ev["start"],
                    "end": ev["end"],
                    "all_day": False,
                    "notes": "",
                    "target": "default",
                },
                key=str(ev["key"]),
            )
        )
    if helper is None:
        from agent_harbor.worker.engine_email import HarborMac

        helper = HarborMac(s.helper)
    ex = X.Executor(helper, X.Ledger(Path(s.state_dir) / "ledger"))
    effects = ex.perform(decisions)
    return {"effects": [e.as_dict() for e in effects]}
