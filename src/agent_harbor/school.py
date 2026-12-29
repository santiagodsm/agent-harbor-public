"""The school brief, child-centred (handoff 2026-10-29 section 5 item 5 S1; family doc v0.7
"Weekly school brief" and "EXA sources and child grade progression"; contract by N0 0099, filled
by S1 0112). Tables `child_profile`, `child_enrollment`, `school_source`, `school_issue`,
`school_brief` (0044). Public pages only, no login; originals through harbor-files; text from
PDFs by code, image-only pages by Claude vision (Sonnet) in the worker; no local OCR.

A shared catalog capability (handoff section 4): every table row and every call carries `person`
and `scope` (today 'owner', 'personal:owner'); children are DATA under his scope, keyed by
a slug ('maya', 'stefanie'); there is no family layer and no agent-name branch.

Coordinator side (this module; plain code, CLAUDE.md Rule 1: no model, no network, no process):

- `seed(db, ...)` (school_admin.py `seed`): the two child profiles, their dated enrollment
  (active 2026-2027 grade 2 / 4, upcoming 2027-2028 grade 3 / 5 unverified), source bindings
  (the URLs from the settings file; school mail by sender domain; calendar),
  and ONE `watch` job per child (`config.source = "school"`, `config.child`). The job's
  `next_run_at` stays NULL: the engine scheduler never fires it (no `school` watcher there); the
  awareness hook `school` (daily 15:30, switch `school`) does, through `daily_tick`. Any older
  single-URL web job on these URLs is paused (the new kind replaces it).
- `daily_tick(co, now)`: one check per active child per local day (job_run slot = that day's
  15:30, unique), enqueued as a worker step (the preview task class, deliver "telegram"; data
  gathered at lease time by `preview_lease_data`).
- `preview_delivered(co, spec, info, ok, rep)` -> `record(...)`: the worker's report is stored:
  sources' health and structure (a change pauses the job for review), every fetched issue (URL,
  grade, year, publication evidence, sha256; a new hash at the same URL is a new version that
  supersedes the old), grade progression (official links and verified year only; summer never
  changes the grade), the brief (each item cited: page, mail or event; citations checked against
  what was really given), compared with the previous issue (new, changed, overdue), proposed
  actions into the Family Action Tracker (`action_tracker.create`, origin `school`), weather lines
  for outdoor events (`weather.get`). Missing, stale or unreadable issues and paused jobs become
  explicit status notices (attention signals, source `school`).
- Delivery: a brief only for a new or changed issue; never in quiet hours; the first brief of a
  child and anything ready in quiet hours is held to the next 07:40 local (`release_held`, run
  from the 60 s attention producer slot). Reminder writes only through the approval card on the
  brief ([Remind me n] bound to the proposal's payload hash, single use, the scope owner only;
  gateway/school_card.py): the approved reminder is an engine `remind` job (Telegram).
- Task 0120 (S1b): dated `calendar_event` items go into the FAMILY calendar automatically (his
  standing ask; shared with his partner). The worker writes (school_worker.calendar_step, through the
  engine executor and harbor-mac, alerts as alarms on the event); rules in school_calendar.py.
  Here: the lease carries the kill switch `school_calendar` (missing = on), the rows already
  recorded (`school_calendar_event`, 0049) and the other children's names; `record` keeps only
  what code planned from the validated items, links each event to its tracker item, and the brief
  card says once what was added, with [Undo calendar] (sch:u:, the scope owner only, single use: a
  worker step removes only those events by their harbor URL). The card follows the brief's quiet
  hours, and is held to 07:40 when the push caps are reached.

Contract (signatures fixed by N0):

    check(c, person, scope, *, child) -> Result
    status(c, person, scope, *, child=None) -> Result
    daily_tick(co, now) -> None
    attention_signals(co, now) -> list[attention.Signal]   attention.PRODUCERS `school`
    summary_items(c, person, scope, kind, now, tz) -> list[dict]   summaries.SECTION_PROVIDERS

Engine ops (catalog: Shelly, personal scopes): `school_status`, `school_brief_show` (read),
`school_check` (mutating). Preview kind: `school --child <slug>` (discovery and brief draft,
result to the preview file, nothing posted, nothing stored).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor import school_discovery as D
from agent_harbor.awareness._contract import Result
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.school")

AVAILABLE_OPS: frozenset[str] = frozenset({"school_status", "school_brief_show", "school_check"})
PREVIEW_KINDS: frozenset[str] = frozenset({"school"})
SWITCH = "school"
CAL_SWITCH = "school_calendar"  # task 0120 S1b: the family calendar writes
CHECK_AT = "15:30"
HOLD_AT = time(7, 40)  # held briefs go out after the today summary (handoff section 17)
MAIL_SENDER_DOMAIN = SETTINGS.school_domain
SCHOOL = SETTINGS.school_name
KIND = "school"  # preview kind / engine_usage kind
DELIVER = "telegram"
JOB_SOURCE = "school"
CB = "sch:"  # callback prefix (gateway/school_card.py)
OUT_KIND = "school:"  # outbound_message.kind school:<brief_id>
NOTICE_DEDUPE_DAYS = 7
MAIL_DAYS = 21
CAL_DAYS = 30
MAX_ITEM = 240
STUCK_S = 6 * 3600  # a dispatched check older than this (no report) counts as failed
FAIL_PAUSE_AFTER = 3  # = engine.jobs.FAILING_AFTER: repeated failure -> the job stops for review
PERSONAL = ("shelly", "personal:owner", "owner")  # (caller, scope, owner) of the seed

# The registry of children from harbor.toml. URLs are used exactly as written there.
SEED = tuple(
    {
        "child": c["key"],
        "display_name": c["name"],
        "grade": str(c["grade"]),
        "upcoming": str(c["next_grade"]),
        "sources": tuple((k, c[k]) for k in ("grade_page", "newsletter_archive") if c.get(k)),
    }
    for c in SETTINGS.school_children
)
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_URL_RE = re.compile(r"https?://\S+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clock(db) -> datetime:
    return db.clock() if hasattr(db, "clock") else datetime.now(UTC)


def _rows(c, sql: str, params=()) -> list:
    return list(c.execute(sql, params).fetchall()) if not hasattr(c, "query") else c.query(sql, params)


def _one(c, sql: str, params=()):
    if hasattr(c, "one"):
        return c.one(sql, params)
    return c.execute(sql, params).fetchone()


def _j(v, default):
    try:
        out = json.loads(v) if isinstance(v, str) else v
    except (TypeError, ValueError):
        return default
    return out if isinstance(out, type(default)) else default


def _switch_on() -> bool:
    from agent_harbor.awareness import switches as SW

    return SW.enabled(SWITCH)


def _cal_switch_on() -> bool:
    from agent_harbor.awareness import switches as SW

    return SW.enabled(CAL_SWITCH)


def _tz(c, person: str, scope: str, cfg=None) -> str:
    from agent_harbor.awareness import attention as A

    return A.tz_for(c, person, scope, cfg)


def clean(text, n: int = MAX_ITEM) -> str:
    """Model-written text from T3 sources, shown as one line: no control characters, no links."""
    s = _CTRL_RE.sub(" ", str(text or ""))
    s = _URL_RE.sub("[link]", s)
    return " ".join(s.split())[:n]


# ---- seed (school_admin.py) -------------------------------------------------------------------------


def seed(
    db, *, person: str, scope: str, caller: str, owner: str, today: date | None = None, tz: str | None = None
) -> list[str]:
    """Create (or complete) the two child profiles, enrollments, sources and jobs. Idempotent: an
    existing profile keeps its rows; missing pieces are added. Returns the lines to print."""
    from agent_harbor.engine.jobs import local_tz_name

    tz = tz or local_tz_name()
    today = today or _clock(db).astimezone(ZoneInfo(tz)).date()
    year = D.school_year_of(today)
    nxt = D.next_year(year)
    now = db.now()
    lines: list[str] = []
    with db.tx() as c:
        for s in SEED:
            child = s["child"]
            row = c.execute(
                "SELECT * FROM child_profile WHERE person=? AND scope=? AND child=?", (person, scope, child)
            ).fetchone()
            if row is None:
                cur = c.execute(
                    "INSERT INTO child_profile (caller, scope, owner, person, child, display_name, school,"
                    " school_domain, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'active', ?, "
                    "?)",
                    (
                        caller,
                        scope,
                        owner,
                        person,
                        child,
                        s["display_name"],
                        SCHOOL,
                        MAIL_SENDER_DOMAIN,
                        now,
                        now,
                    ),
                )
                cid = int(cur.lastrowid)
                lines.append(f"{child}: profile {cid} created")
            else:
                cid = int(row["child_id"])
                lines.append(f"{child}: profile {cid} exists")
            ev = json.dumps([{"kind": "parent_supplied", "grade": s["grade"], "year": year, "at": now}])
            c.execute(
                "INSERT OR IGNORE INTO child_enrollment (child_id, person, scope, academic_year, grade, "
                "status,"
                " effective_from, effective_to, evidence, verified_at, created_at, updated_at)"
                " VALUES (?,?,?,?,?, 'active', ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    person,
                    scope,
                    year,
                    s["grade"],
                    D.year_bounds(year)[0].isoformat(),
                    D.year_bounds(year)[1].isoformat(),
                    ev,
                    now,
                    now,
                    now,
                ),
            )
            c.execute(
                "INSERT OR IGNORE INTO child_enrollment (child_id, person, scope, academic_year, grade, "
                "status,"
                " evidence, created_at, updated_at) VALUES (?,?,?,?,?, 'upcoming', '[]', ?, ?)",
                (cid, person, scope, nxt, s["upcoming"], now, now),
            )
            enr = c.execute(
                "SELECT enrollment_id FROM child_enrollment WHERE child_id=? AND status='active'", (cid,)
            ).fetchone()
            for kind, url in s["sources"]:
                if (
                    c.execute(
                        "SELECT 1 FROM school_source WHERE child_id=? AND kind=? AND url=?", (cid, kind, url)
                    ).fetchone()
                    is None
                ):
                    c.execute(
                        "INSERT INTO school_source (child_id, enrollment_id, person, scope, kind, url, "
                        "status,"
                        " note, created_at, updated_at) VALUES (?,?,?,?,?,?, 'active', 'user supplied', ?, "
                        "?)",
                        (cid, enr["enrollment_id"] if enr else None, person, scope, kind, url, now, now),
                    )
            for kind in ("mail", "calendar"):
                if (
                    c.execute(
                        "SELECT 1 FROM school_source WHERE child_id=? AND kind=?", (cid, kind)
                    ).fetchone()
                    is None
                ):
                    c.execute(
                        "INSERT INTO school_source (child_id, person, scope, kind, sender_domain, status, "
                        "note,"
                        " created_at, updated_at) VALUES (?,?,?,?,?, 'active', ?, ?, ?)",
                        (
                            cid,
                            person,
                            scope,
                            kind,
                            MAIL_SENDER_DOMAIN if kind == "mail" else None,
                            "school mail by sender domain"
                            if kind == "mail"
                            else "school events in his calendar",
                            now,
                            now,
                        ),
                    )
            prof = c.execute("SELECT job_id FROM child_profile WHERE child_id=?", (cid,)).fetchone()
            job_ok = (
                prof["job_id"] is not None
                and c.execute(
                    "SELECT 1 FROM job WHERE job_id=? AND status IN ('active','paused','failing')",
                    (prof["job_id"],),
                ).fetchone()
            )
            if not job_ok:
                cfg = {"source": JOB_SOURCE, "child": child}
                cur = c.execute(
                    "INSERT INTO job (caller, scope, owner, creator, kind, title, schedule, tz, anchor_at,"
                    " offset_s, catch_up, grace_s, brief, config, status, next_slot, next_run_at, created_at,"
                    " updated_at) VALUES (?,?,?, 'owner', 'watch', ?, ?, ?, ?, 0, 'skip', NULL, '', ?,"
                    " 'active', NULL, NULL, ?, ?)",
                    (
                        caller,
                        scope,
                        owner,
                        f"School brief: {s['display_name']}",
                        "cron 30 15 * * *",
                        tz,
                        now,
                        json.dumps(cfg, sort_keys=True),
                        now,
                        now,
                    ),
                )
                jid = int(cur.lastrowid)
                c.execute("UPDATE child_profile SET job_id=?, updated_at=? WHERE child_id=?", (jid, now, cid))
                lines.append(f"{child}: job {jid} created (school check daily {CHECK_AT} {tz})")
            # the single-URL watch on these sources is replaced by the school kind: pause it
            urls = {u for _, u in s["sources"]}
            for r in c.execute(
                "SELECT job_id, config FROM job WHERE status IN ('active','failing') AND kind IN "
                "('watch','run')"
            ).fetchall():
                jc = _j(r["config"], {})
                if jc.get("source") == "web" and jc.get("url") in urls:
                    c.execute(
                        "UPDATE job SET status='paused', updated_at=? WHERE job_id=?", (now, r["job_id"])
                    )
                    lines.append(f"{child}: web job {r['job_id']} paused (replaced by the school brief)")
    db.audit("cli", "school.seed", "ok", metadata={"person": person, "scope": scope, "year": year})
    return lines


# ---- lookups ----------------------------------------------------------------------------------------


def profile(c, person: str, scope: str, child: str):
    return _one(
        c, "SELECT * FROM child_profile WHERE person=? AND scope=? AND child=?", (person, scope, child)
    )


def profiles(c, person: str, scope: str) -> list:
    return _rows(c, "SELECT * FROM child_profile WHERE person=? AND scope=? ORDER BY child", (person, scope))


def school_mates(c, p) -> list:
    """The other children of the same person and scope at the same school (school name, lower and
    trimmed, or a non-empty school_domain). A schoolwide item becomes one event for all of them."""

    def norm(v) -> str:
        return " ".join(str(v or "").lower().split())

    school, domain = norm(p["school"]), norm(p["school_domain"])
    out = []
    for r in profiles(c, p["person"], p["scope"]):
        if int(r["child_id"]) == int(p["child_id"]) or r["status"] != "active":
            continue
        if (school and norm(r["school"]) == school) or (domain and norm(r["school_domain"]) == domain):
            out.append(r)
    return out


def mates_for_plan(c, p) -> list[dict]:
    return [{"child": r["child"], "display_name": r["display_name"]} for r in school_mates(c, p)]


def enrollment(c, child_id: int, status: str = "active"):
    return _one(
        c,
        "SELECT * FROM child_enrollment WHERE child_id=? AND status=? ORDER BY academic_year DESC LIMIT 1",
        (child_id, status),
    )


def sources(c, child_id: int) -> list:
    return _rows(c, "SELECT * FROM school_source WHERE child_id=? ORDER BY source_id", (child_id,))


def _latest_issue(c, child_id: int, status_in=("extracted", "briefed")):
    q = ",".join("?" * len(status_in))
    return _one(
        c,
        f"SELECT * FROM school_issue WHERE child_id=? AND status IN ({q})"
        " ORDER BY COALESCE(issue_date, listed_date, fetched_at) DESC, issue_id DESC LIMIT 1",
        (child_id, *status_in),
    )


def _mail(c, scope: str, domain: str, now: datetime) -> list[dict]:
    """School mail the mail watcher already read (mail_item, filled through the mail store
    reader), by sender domain. T3: the worker fences it."""
    since = int((now - timedelta(days=MAIL_DAYS)).timestamp())
    try:
        rows = _rows(
            c,
            "SELECT item_id, sender_address, subject, summary, date_received FROM mail_item"
            " WHERE scope=? AND date_received >= ? AND (lower(sender_address) LIKE ? OR "
            "lower(sender_address) LIKE ?)"
            " ORDER BY date_received DESC LIMIT 15",
            (scope, since, f"%@{domain.lower()}", f"%.{domain.lower()}"),
        )
    except Exception:  # noqa: BLE001 - an older schema: no mail
        return []
    return [
        {
            "ref": f"mail:{r['item_id']}",
            "from": str(r["sender_address"])[:120],
            "subject": str(r["subject"] or "")[:200],
            "summary": str(r["summary"] or "")[:300],
            "date": datetime.fromtimestamp(int(r["date_received"]), UTC).date().isoformat()
            if r["date_received"]
            else None,
        }
        for r in rows
    ]


_SCHOOL_WORDS = re.compile(
    r"\b(school|escuela|colegio|exa|example academy|field trip|conference|pta|pto)\b", re.I
)


def _calendar(c, person: str, scope: str, names: list[str], now: datetime) -> list[dict]:
    """School events from the calendar watcher's last snapshot (internal disk), by keyword or the
    child's name. T3: the worker fences it."""
    from pathlib import Path

    out: list[dict] = []
    try:
        rows = _rows(
            c,
            "SELECT j.job_id, j.config, w.snapshot_path FROM job j JOIN watch_cursor w ON w.job_id = j.job_id"
            " WHERE j.scope=? AND j.status IN ('active','failing')",
            (scope,),
        )
    except Exception:  # noqa: BLE001
        return []
    lo, hi = now - timedelta(days=1), now + timedelta(days=CAL_DAYS)
    rx = re.compile("|".join(re.escape(n) for n in names if n), re.I) if names else None
    for r in rows:
        cfg = _j(r["config"], {})
        if cfg.get("source") != "calendar" or not cfg.get("awareness") or not r["snapshot_path"]:
            continue
        try:
            snap = json.loads(Path(r["snapshot_path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for ev in (snap or {}).get("events") or []:
            if not isinstance(ev, dict):
                continue
            blob = f"{ev.get('title') or ''} {ev.get('location') or ''}"
            if not (_SCHOOL_WORDS.search(blob) or (rx and rx.search(blob))):
                continue
            try:
                st = datetime.fromisoformat(str(ev.get("start")).replace("Z", "+00:00"))
                st = st if st.tzinfo else st.replace(tzinfo=UTC)
            except ValueError:
                continue
            if not (lo <= st <= hi):
                continue
            key = hashlib.sha256(f"{ev.get('id')}|{ev.get('start')}".encode()).hexdigest()[:12]
            out.append(
                {
                    "ref": f"cal:{key}",
                    "title": str(ev.get("title") or "")[:200],
                    "start": str(ev.get("start"))[:40],
                    "end": str(ev.get("end") or "")[:40],
                    "location": str(ev.get("location") or "")[:120],
                }
            )
    return out[:20]


def lease_data(c, person: str, scope: str, child: str, now: datetime, *, run_id: int | None = None) -> dict:
    """Everything the worker step needs, gathered by code (inside lease_next's transaction or a
    preview). Never raises for a missing child: the worker says so."""
    from agent_harbor.awareness import models as M

    p = profile(c, person, scope, child) if _SLUG_RE.match(str(child or "")) else None
    if p is None:
        return {"child": child, "error": f"no school profile for {child!r} in {scope}"}
    tz = _tz(c, person, scope)
    today = now.astimezone(ZoneInfo(tz)).date()
    enr = enrollment(c, p["child_id"])
    up = enrollment(c, p["child_id"], "upcoming")
    srcs = sources(c, p["child_id"])
    known = _rows(
        c,
        "SELECT issue_id, url, sha256, issue_date FROM school_issue WHERE child_id=? ORDER BY issue_id "
        "DESC LIMIT 40",
        (p["child_id"],),
    )
    cur = _latest_issue(c, p["child_id"], ("extracted", "briefed", "unreadable", "new"))
    mates = school_mates(c, p)
    mates_known = [  # marked: only schoolwide items dedupe against a mate's rows
        k | {"mate": m["child"]} for m in mates for k in calendar_known(c, int(m["child_id"]))
    ]
    return {
        "child": child,
        "person": person,
        "scope": scope,
        "now": now.astimezone(UTC).isoformat(),
        "calendar_on": _cal_switch_on(),
        "calendar_known": calendar_known(c, int(p["child_id"])) + mates_known,
        "mates": [{"child": m["child"], "display_name": m["display_name"]} for m in mates],
        "other_children": [
            r["display_name"] for r in profiles(c, person, scope) if int(r["child_id"]) != int(p["child_id"])
        ],
        "child_id": int(p["child_id"]),
        "display_name": p["display_name"],
        "school": p["school"],
        "today": today.isoformat(),
        "tz": tz,
        "run_id": run_id,
        "enrollment": (
            {
                "enrollment_id": enr["enrollment_id"],
                "academic_year": enr["academic_year"],
                "grade": enr["grade"],
            }
            if enr
            else None
        ),
        "upcoming": (
            {"enrollment_id": up["enrollment_id"], "academic_year": up["academic_year"], "grade": up["grade"]}
            if up
            else None
        ),
        "sources": [
            {"source_id": s["source_id"], "kind": s["kind"], "url": s["url"], "status": s["status"]}
            for s in srcs
            if s["status"] in ("active", "stale")
            and (enr is None or s["enrollment_id"] in (None, enr["enrollment_id"]))
        ],
        "known": [{"url": k["url"], "sha256": k["sha256"], "issue_date": k["issue_date"]} for k in known],
        "current": {"url": cur["url"], "sha256": cur["sha256"]} if cur else None,
        "mail": _mail(c, scope, p["school_domain"] or MAIL_SENDER_DOMAIN, now),
        "calendar": _calendar(c, person, scope, [p["display_name"]], now),
        "extract_model": M.lease_model(c, "school_extract", person, scope),
    }


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    if args.get("mode") == "undo":
        return undo_lease_data(
            c, spec["person"], spec["scope"], str(args.get("child") or ""), args.get("brief_id")
        )
    run_id = args.get("run_id") if isinstance(args.get("run_id"), int) else None
    return lease_data(c, spec["person"], spec["scope"], str(args.get("child") or ""), now, run_id=run_id)


def calendar_known(c, child_id: int) -> list[dict]:
    """Every event S1b recorded for this child (added, existing, removed): never planned again."""
    try:
        rows = _rows(
            c,
            "SELECT record_key, event_date, title FROM school_calendar_event WHERE child_id=?"
            " ORDER BY event_id DESC LIMIT 400",
            (child_id,),
        )
    except Exception:  # noqa: BLE001 - a schema before 0049
        return []
    return [{"key": r["record_key"], "date": r["event_date"], "title": r["title"]} for r in rows]


def undo_lease_data(c, person: str, scope: str, child: str, brief_id) -> dict:
    p = profile(c, person, scope, child) if _SLUG_RE.match(str(child or "")) else None
    if p is None or not isinstance(brief_id, int):
        return {"mode": "undo", "child": child, "brief_id": brief_id, "events": []}
    rows = _rows(
        c,
        "SELECT record_key, external_id, title FROM school_calendar_event WHERE child_id=? AND brief_id=?"
        " AND state='added' ORDER BY event_id",
        (p["child_id"], brief_id),
    )
    return {
        "mode": "undo",
        "child": child,
        "brief_id": brief_id,
        "events": [
            {"key": r["record_key"], "external_id": r["external_id"], "title": r["title"]} for r in rows
        ],
    }


# ---- enqueue (coordinator) --------------------------------------------------------------------------


def _enqueue(db, cfg, p, *, run_id: int | None, why: str, extra: dict | None = None) -> int:
    from agent_harbor.awareness import attention as A
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    spec = {
        PV.SPEC_KEY: KIND,
        "args": {"child": p["child"], "run_id": run_id, "why": why, **(extra or {})},
        "deliver": DELIVER,
        "person": p["person"],
        "scope": p["scope"],
        "caller": p["caller"],
    }
    chat = A.chat_for(db, p["person"], cfg) or int(getattr(cfg, "authorized_user_id", 0) or 0)
    if not chat:
        raise RuntimeError("no chat for the school brief")
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
        if run_id is not None:
            c.execute("UPDATE job_run SET task_id=? WHERE run_id=?", (tid, run_id))
    db.audit(
        "coordinator",
        "school.check",
        "queued",
        entity=f"task:{tid}",
        metadata={"child": p["child"], "why": why},
    )
    return tid


def _open_check(db, cfg, p, slot: datetime, why: str) -> int | None:
    """One job_run for the slot (unique per job and slot) and its worker step. None: this slot
    already ran, the job is not active, or a check of this child is still open."""
    from agent_harbor.engine.store import EngineStore

    if p["job_id"] is None:
        return None
    job = db.one("SELECT * FROM job WHERE job_id=?", (p["job_id"],))
    if job is None or job["status"] != "active":
        return None
    store = EngineStore(db)
    busy = db.one(
        "SELECT r.run_id, r.fired_at, t.status FROM job_run r LEFT JOIN task t ON t.task_id = r.task_id"
        " WHERE r.job_id=? AND r.state='dispatched' ORDER BY r.run_id DESC LIMIT 1",
        (p["job_id"],),
    )
    if busy is not None:
        # a check whose task ended without a report (cancelled, lost) or that never answered within
        # STUCK_S is closed as failed, so one lost step never blocks the job for good
        fired = datetime.fromisoformat(str(busy["fired_at"]).replace("Z", "+00:00"))
        ended = busy["status"] in ("completed", "failed", "cancelled")
        if not ended and (_clock(db) - fired).total_seconds() < STUCK_S:
            return None
        if store.finish_run(int(busy["run_id"]), False, "the check never reported back") == "failing":
            _pause(db, p, "the check failed 3 times in a row", _clock(db))
            return None
    rid = store.insert_run(job, slot, "dispatched", False)
    if rid is None:
        return None
    with db.tx() as c:
        c.execute(
            "UPDATE job SET last_run_at=?, updated_at=? WHERE job_id=?", (db.now(), db.now(), job["job_id"])
        )
    try:
        return _enqueue(db, cfg, p, run_id=rid, why=why)
    except Exception as e:  # noqa: BLE001
        store.finish_run(rid, False, f"not queued: {e}")
        return None


def daily_tick(co, now) -> None:
    """Hook `school` (daily 15:30 local, switch `school`): one check per active child."""
    db = co.db
    for p in db.query("SELECT * FROM child_profile WHERE status='active' ORDER BY child_id"):
        try:
            tz = _tz(db, p["person"], p["scope"], co.cfg)
            loc = now.astimezone(ZoneInfo(tz))
            slot = datetime.combine(loc.date(), time(15, 30)).replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)
            _open_check(db, co.cfg, p, slot, "daily")
        except Exception:  # noqa: BLE001 - one child must not stop the other
            log.exception("school daily check for %s failed to start", p["child"])


def check(c, person: str, scope: str, *, child: str, cfg=None) -> Result:
    """Check one child's sources now (manual: the `school_check` op). `c` is the Database."""
    if not _switch_on():
        return Result(False, "the school brief is switched off")
    p = profile(c, person, scope, child)
    if p is None:
        return Result(False, f"no school profile for {child} (school_admin seed creates them)")
    tid = _open_check(c, cfg, p, _clock(c), "manual")
    if tid is None:
        return Result(False, f"{p['display_name']}: a check is already open or the job is paused")
    return Result(True, f"Checking {p['display_name']}'s school pages now.", {"task_id": tid})


# ---- record (coordinator, on completion) ------------------------------------------------------------


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    try:
        report = json.loads(str((rep or {}).get("text") or "{}")) if ok else {}
    except ValueError:
        report = {}
    if not isinstance(report, dict):
        report = {}
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    if args.get("mode") == "undo":
        record_undo(co, spec, ok, report)
        return
    record(
        co,
        person=spec["person"],
        scope=spec["scope"],
        child=str(args.get("child") or ""),
        run_id=args.get("run_id") if isinstance(args.get("run_id"), int) else None,
        task_id=info.get("task_id"),
        ok=ok,
        report=report,
        model=(rep or {}).get("model"),
        cost=(rep or {}).get("cost_usd"),
    )


def _finish_run(db, run_id, ok: bool, error: str | None) -> str | None:
    if run_id is None:
        return None
    from agent_harbor.engine.store import EngineStore

    try:
        return EngineStore(db).finish_run(int(run_id), ok, error)
    except ValueError:
        return None


def _notice(
    db, p, notice: str, text: str, key: str, now: datetime, issue_id: int | None = None
) -> int | None:
    """An explicit status notice (missing, stale, unreadable, paused, review), once per key a week."""
    since = (now - timedelta(days=NOTICE_DEDUPE_DAYS)).isoformat()
    for r in db.query(
        "SELECT body FROM school_brief WHERE child_id=? AND kind='status_notice' AND notice=? AND "
        "created_at>=?",
        (p["child_id"], notice, since),
    ):
        if _j(r["body"], {}).get("key") == key:
            return None
    t = db.now()
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO school_brief (caller, scope, owner, person, child_id, issue_id, kind, status, body,"
            " notice, created_at, updated_at) VALUES (?,?,?,?,?,?, 'status_notice', 'draft', ?, ?, ?, ?)",
            (
                p["caller"],
                p["scope"],
                p["owner"],
                p["person"],
                p["child_id"],
                issue_id,
                json.dumps({"key": key, "text": clean(text, 400)}),
                notice,
                t,
                t,
            ),
        )
        return int(cur.lastrowid)


def _pause(db, p, why: str, now: datetime) -> None:
    with db.tx() as c:
        c.execute("UPDATE job SET status='paused', updated_at=? WHERE job_id=?", (db.now(), p["job_id"]))
    db.audit("coordinator", "school.pause", "ok", entity=f"job:{p['job_id']}", metadata={"why": why[:200]})
    _notice(
        db,
        p,
        "paused",
        f"{p['display_name']}'s school check is paused for review: {why}",
        f"paused:{why[:60]}",
        now,
    )


def _alerts(raw) -> list[int]:
    """The schema's `alerts` ([{"before_minutes": int}]) as plain minutes; anything else dropped.
    Bounds, quiet hours and the cap are school_calendar.model_alarms' job."""
    out = []
    for a in raw[:6] if isinstance(raw, list) else []:
        m = a.get("before_minutes") if isinstance(a, dict) else None
        if isinstance(m, int) and not isinstance(m, bool):
            out.append(m)
    return out


def validate_items(items, *, pages: int, mail_refs: set[str], cal_refs: set[str]) -> tuple[list[dict], int]:
    """Keep only well-formed items with a real citation (a page of this PDF, or a mail / event ref
    that was given). Returns (kept, dropped)."""
    kept, dropped = [], 0
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("section") not in D.SECTIONS:
            dropped += 1
            continue
        cite = str(it.get("cite") or "").strip()
        m = re.fullmatch(r"p(\d{1,3})", cite)
        if m:
            if not (1 <= int(m.group(1)) <= max(pages, 0)):
                dropped += 1
                continue
        elif cite not in mail_refs and cite not in cal_refs:
            dropped += 1
            continue
        text = clean(it.get("text"))
        if not text:
            dropped += 1
            continue
        d = it.get("date")
        try:
            d = date.fromisoformat(str(d)[:10]).isoformat() if d else None
        except ValueError:
            d = None
        propose = (
            it.get("propose")
            if it.get("propose") in ("none", "reminder", "calendar_event", "track")
            else "none"
        )
        out = {
            "section": it["section"],
            "text": text,
            "date": d,
            "time": clean(it.get("time"), 20) or None,
            "cite": cite,
            "where": clean(it.get("where"), 80),
            "applies": it.get("applies")
            if it.get("applies") in ("grade", "schoolwide", "class", "unknown")
            else "unknown",
            "outdoor": it.get("outdoor") is True,
            "propose": propose,
            "prep": it.get("prep") is True,  # S1b: the fallback alerts a week ahead
            # S1b: the alerts the model chose (schema field only; school_calendar checks them)
            "alerts": _alerts(it.get("alerts")),
        }
        out["key"] = D.item_key(out)
        kept.append(out)
    return kept, dropped


def _cite_label(it: dict) -> str:
    c = it["cite"]
    if c.startswith("p"):
        return f"p. {c[1:]}" + (f", {it['where']}" if it.get("where") else "")
    return "school mail" if c.startswith("mail:") else "calendar"


def _reminder_when(it: dict, tz: str) -> datetime | None:
    """When an approved reminder pings: the evening before (18:00) for things to bring or a dated
    deadline, 08:00 the day of for an event."""
    if not it.get("date"):
        return None
    d = date.fromisoformat(it["date"])
    z = ZoneInfo(tz)
    if it["section"] == "events":
        return datetime.combine(d, time(8, 0)).replace(tzinfo=z)
    return datetime.combine(d - timedelta(days=1), time(18, 0)).replace(tzinfo=z)


def proposal_hash(brief_id: int, n: int, prop: dict) -> str:
    raw = json.dumps(
        {"brief": brief_id, "n": n, **{k: prop.get(k) for k in ("type", "text", "when", "cite")}},
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _weather_line(db, p, it: dict, now_date: date) -> str | None:
    if not it.get("outdoor") or not it.get("date"):
        return None
    try:
        d = date.fromisoformat(it["date"])
    except ValueError:
        return None
    ahead = (d - now_date).days
    if not (0 <= ahead <= 6):
        return None
    try:
        from agent_harbor import weather

        r = weather.get(db, p["person"], p["scope"], place="home", kind="forecast", days=ahead + 1)
    except Exception:  # noqa: BLE001 - weather is a nice-to-have line
        return None
    if not getattr(r, "ok", False) or not getattr(r, "available", False):
        return None
    return clean(f"Weather {d:%a %b} {d.day}: {r.text}", 200)


def record(
    co, *, person: str, scope: str, child: str, run_id, task_id, ok: bool, report: dict, model=None, cost=None
) -> dict:
    """Store one check's report and act on it (see the module docstring). Returns a summary dict
    (tests). Never raises for a bad report."""
    db = co.db
    now = _clock(db)
    p = profile(db, person, scope, child)
    out: dict = {"brief_id": None, "notices": [], "issues": 0, "progression": None}
    if p is None:
        _finish_run(db, run_id, False, "no profile")
        return out
    tz = _tz(db, person, scope, co.cfg)
    today = now.astimezone(ZoneInfo(tz)).date()
    if not ok or not report or report.get("child") != child:
        st = _finish_run(db, run_id, False, "the worker step failed")
        if st == "failing":
            _pause(db, p, "the check failed 3 times in a row", now)
        return out

    t = db.now()
    srcs = {int(s["source_id"]): s for s in sources(db, p["child_id"])}
    page_ok = 0
    # 1. sources: health and structure (a change pauses the job for review)
    structure_change = None
    for s in report.get("sources") or []:
        sid = s.get("source_id")
        if not isinstance(sid, int) or sid not in srcs:
            continue
        row = srcs[sid]
        if s.get("url") != row["url"]:
            continue  # an archive found on the page: evidence only, not a binding
        with db.tx() as c:
            if s.get("ok"):
                page_ok += 1
                new_sha = str(s.get("structure_sha256") or "") or None
                if row["structure_sha256"] and new_sha and new_sha != row["structure_sha256"]:
                    structure_change = f"the page {row['url']} changed its structure"
                c.execute(
                    "UPDATE school_source SET consecutive_failures=0, last_checked_at=?, last_ok_at=?,"
                    " structure_sha256=COALESCE(structure_sha256, ?), status=CASE WHEN status='broken' "
                    "THEN 'active'"
                    " ELSE status END, updated_at=? WHERE source_id=?",
                    (t, t, new_sha, t, sid),
                )
            else:
                c.execute(
                    "UPDATE school_source SET consecutive_failures=consecutive_failures+1, last_checked_at=?,"
                    " note=?, status=CASE WHEN consecutive_failures+1 >= ? THEN 'broken' ELSE status END,"
                    " updated_at=? WHERE source_id=?",
                    (t, clean(s.get("error"), 200), FAIL_PAUSE_AFTER, t, sid),
                )
    if structure_change:
        with db.tx() as c:
            c.execute(
                "UPDATE school_source SET status='paused', updated_at=? WHERE child_id=? AND kind IN"
                " ('grade_page','newsletter_archive')",
                (t, p["child_id"]),
            )
        _finish_run(db, run_id, True, None)
        _pause(db, p, structure_change, now)
        out["notices"].append("paused")
        return out
    if page_ok == 0:
        st = _finish_run(db, run_id, False, "no school page could be read")
        if st == "failing":
            _pause(db, p, "no school page could be read 3 times in a row", now)
            out["notices"].append("paused")
        return out

    # 2. issues: URL, grade, year, publication evidence, sha256; same URL + new hash = new version
    enr = enrollment(db, p["child_id"])
    grade_src = next((s for s in srcs.values() if s["kind"] == "grade_page"), None)
    by_url = {s["url"]: s for s in srcs.values() if s["url"]}
    ids: dict[str, int] = {}
    for i in report.get("issues") or []:
        if not isinstance(i, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(i.get("sha256") or "")):
            continue
        origin = (i.get("evidence") or {}).get("listed_on")
        src = by_url.get(origin) or grade_src
        if src is None or not str(i.get("url") or "").startswith("http"):
            continue
        with db.tx() as c:
            prev = c.execute(
                "SELECT issue_id, sha256 FROM school_issue WHERE child_id=? AND url=? AND "
                "status!='superseded'"
                " ORDER BY issue_id DESC LIMIT 1",
                (p["child_id"], i["url"]),
            ).fetchone()
            cur = c.execute(
                "INSERT OR IGNORE INTO school_issue (source_id, child_id, person, scope, url, filename, "
                "title, grade,"
                " academic_year, listed_date, issue_date, publication_evidence, sha256, supersedes_issue_id,"
                " status, fetched_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'new', "
                "?, ?, ?)",
                (
                    src["source_id"],
                    p["child_id"],
                    person,
                    scope,
                    i["url"][:2000],
                    clean(i.get("filename"), 200),
                    clean(i.get("title"), 200),
                    str(i.get("grade") or (enr["grade"] if enr else "")) or None,
                    i.get("academic_year"),
                    i.get("listed_date"),
                    i.get("issue_date"),
                    json.dumps(i.get("evidence") or {}, sort_keys=True)[:4000],
                    i["sha256"],
                    prev["issue_id"] if prev is not None and prev["sha256"] != i["sha256"] else None,
                    t,
                    t,
                    t,
                ),
            )
            if cur.rowcount == 1:
                out["issues"] += 1
                if prev is not None and prev["sha256"] != i["sha256"]:
                    c.execute(
                        "UPDATE school_issue SET status='superseded', updated_at=? WHERE issue_id=?",
                        (t, prev["issue_id"]),
                    )
            row = c.execute(
                "SELECT issue_id FROM school_issue WHERE source_id=? AND url=? AND sha256=?",
                (src["source_id"], i["url"], i["sha256"]),
            ).fetchone()
            ids[i["sha256"]] = int(row["issue_id"])

    # 3. grade progression: official links and verified year only; summer changes nothing
    out["progression"] = _progression(db, p, report, today, now)

    # 4. the chosen issue
    chosen = report.get("chosen")
    if not chosen or chosen not in ids:
        why = clean(report.get("why") or "no applicable issue", 200)
        old = report.get("stale_newest")
        try:
            old_d = date.fromisoformat(str(old)[:10]) if old else None
        except ValueError:
            old_d = None
        if old_d and enr is not None and not D.in_summer(today, enr["academic_year"]):
            # task 0123: only old issues on the site. Never brief from one; say so plainly.
            nid = _notice(
                db,
                p,
                "stale",
                f"{p['display_name']} (grade {enr['grade']}): there is no current newsletter. The newest "
                f"one on the school's site is from {old_d} ({(today - old_d).days} days old), so no brief "
                "from it.",
                f"stale:{old_d}",
                now,
            )
            if nid:
                out["notices"].append("stale")
        elif enr is not None and not D.in_summer(today, enr["academic_year"]):
            nid = _notice(
                db,
                p,
                "missing",
                f"{p['display_name']} (grade {enr['grade']}): no current newsletter found. {why}",
                f"missing:{today.isocalendar()[:2]}",
                now,
            )
            if nid:
                out["notices"].append("missing")
        _finish_run(db, run_id, True, None)
        return out
    iid = ids[chosen]
    issue = db.one("SELECT * FROM school_issue WHERE issue_id=?", (iid,))
    if report.get("unchanged"):
        stale_days = _stale_days(db, person, scope)
        d = issue["issue_date"] or issue["listed_date"]
        if d and enr and not D.in_summer(today, enr["academic_year"]):
            age = (today - date.fromisoformat(d[:10])).days
            if age > stale_days:
                nid = _notice(
                    db,
                    p,
                    "stale",
                    f"{p['display_name']}: the newest newsletter is from {d[:10]} ({age} days old).",
                    f"stale:{iid}",
                    now,
                    iid,
                )
                if nid:
                    out["notices"].append("stale")
        _finish_run(db, run_id, True, None)
        return out
    d0 = issue["issue_date"] or issue["listed_date"]
    if enr and d0 and D.in_summer(today, enr["academic_year"]):
        if date.fromisoformat(d0[:10]) < date(today.year, D.SUMMER_MONTHS[0], 1):
            # summer: an old weekly issue found late is history, not current news (v0.7)
            _finish_run(db, run_id, True, None)
            return out
    with db.tx() as c:
        c.execute(
            "UPDATE school_issue SET file_id=COALESCE(?, file_id), text_method=?, updated_at=? WHERE "
            "issue_id=?",
            (
                report.get("file_id"),
                report.get("text_method")
                if report.get("text_method") in ("code", "vision", "mixed", "none")
                else None,
                t,
                iid,
            ),
        )
    if report.get("unreadable"):
        with db.tx() as c:
            c.execute("UPDATE school_issue SET status='unreadable', updated_at=? WHERE issue_id=?", (t, iid))
        nid = _notice(
            db,
            p,
            "unreadable",
            f"{p['display_name']}: the newsletter {issue['filename'] or ''} could not be read (no text, "
            "and vision did not work).",
            f"unreadable:{iid}",
            now,
            iid,
        )
        if nid:
            out["notices"].append("unreadable")
        _finish_run(db, run_id, True, None)
        return out
    if report.get("brief_failed"):
        reason = "the brief step failed"
        _notice(
            db,
            p,
            "unreadable",
            f"{p['display_name']}: a new newsletter is in, but {reason}; the next check tries again.",
            f"nobrief:{iid}",
            now,
            iid,
        )
        with db.tx() as c:  # not stored as known: the next check reads it again
            c.execute("DELETE FROM school_issue WHERE issue_id=? AND status='new'", (iid,))
        _finish_run(db, run_id, not report.get("brief_failed"), reason)
        return out

    # 5. items: every one cited; compare with the previous issue
    npages = int(report.get("pages") or 0)
    mail_refs = {m["ref"] for m in _mail(db, scope, p["school_domain"] or MAIL_SENDER_DOMAIN, now)}
    cal_refs = {e["ref"] for e in _calendar(db, person, scope, [p["display_name"]], now)}
    items, dropped = validate_items(report.get("items"), pages=npages, mail_refs=mail_refs, cal_refs=cal_refs)
    prev_issue = (  # a replacement compares with the version it replaces
        db.one("SELECT * FROM school_issue WHERE issue_id=?", (issue["supersedes_issue_id"],))
        if issue["supersedes_issue_id"] is not None
        else _latest_issue(db, p["child_id"])
    )
    prev_items = (
        _j(prev_issue["extracted"], {}).get("items", [])
        if prev_issue is not None and prev_issue["issue_id"] != iid
        else []
    )
    changes = D.compare(items, prev_items, today)
    cal = _record_calendar(db, p, issue, items, report, now, tz)
    with db.tx() as c:
        c.execute(
            "UPDATE school_issue SET extracted=?, status='extracted', updated_at=? WHERE issue_id=?",
            (
                json.dumps(
                    {
                        "items": items,
                        "dropped": dropped,
                        "review": [clean(x, 200) for x in report.get("review") or []],
                    },
                    ensure_ascii=False,
                ),
                t,
                iid,
            ),
        )
    out["brief_id"] = _brief(
        co, p, enr, issue, items, changes, report, prev_issue, now, tz, task_id, model, cost, cal=cal
    )
    out["calendar"] = {k: len(v) if isinstance(v, list) else v for k, v in cal.items()}
    from agent_harbor import family_folder as FF  # task 0140 (WP9): School tracker + note for Andrea

    FF.from_school(db, co.cfg, p["display_name"], items, now)
    _finish_run(db, run_id, True, None)
    return out


# ---- S1b: the family calendar (task 0120) ------------------------------------------------------------


def _record_calendar(db, p, issue, items, report, now, tz) -> dict:
    """Store what the worker wrote to (or found in) the family calendar. Only events code plans
    from the validated items count; anything else in the report is ignored (and audited if it was
    really written, so it can still be undone by hand)."""
    from agent_harbor import school_calendar as C

    rc = report.get("calendar") if isinstance(report.get("calendar"), dict) else {}
    out: dict = {
        "added": [],
        "existing": [],
        "failed": [],
        "why": clean(rc.get("why"), 200),
        "alarms": rc.get("alarms"),
    }
    if not rc:
        return out
    planned, _ = C.plan(
        items,
        person=p["person"],
        scope=p["scope"],
        child=p["child"],
        display_name=p["display_name"],
        issue_url=issue["url"],
        tz=tz,
        now=now,
        mates=mates_for_plan(db, p),  # the worker's keys and titles (joint schoolwide events)
    )
    by_key = {e["key"]: e for e in planned}
    t = db.now()
    for kind, rows in (("added", rc.get("events")), ("existing", rc.get("existing"))):
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            key = str(r.get("key") or "")
            e = by_key.get(key)
            if kind == "added" and r.get("state") != "done":
                if e is not None:
                    out["failed"].append({"title": e["title"], "error": clean(r.get("error"), 120)})
                continue
            if e is None:
                if kind == "added" and re.fullmatch(r"[0-9a-f]{64}", key):
                    db.audit(
                        "coordinator",
                        "school.calendar",
                        "unplanned",
                        entity=f"school_issue:{issue['issue_id']}",
                        metadata={"key": key, "external_id": str(r.get("external_id") or "")[:200]},
                    )
                continue
            # what the worker set (it planned with its own `now`, so a re-plan here may drop one
            # that became past meanwhile): only sane values, as many as the plan allows
            alarms = [
                int(m)
                for m in r.get("alarms") or []
                if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= C.ALERT_MAX + C.DAY
            ][: C.ALERTS_MAX]
            with db.tx() as c:
                cur = c.execute(
                    "INSERT OR IGNORE INTO school_calendar_event (person, scope, child_id, record_key,"
                    " source_ref, issue_id, item_key, cite, title, event_date, start_at, end_at, all_day,"
                    " prep, alarms, external_id, existing_title, state, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        p["person"],
                        p["scope"],
                        p["child_id"],
                        key,
                        e["source_ref"][:2400],
                        issue["issue_id"],
                        e["item_key"],
                        e["cite"],
                        e["title"],
                        e["date"],
                        e["start"],
                        e["end"],
                        1 if e["all_day"] else 0,
                        1 if e["prep"] else 0,
                        json.dumps(alarms if kind == "added" else []),
                        str(r.get("external_id") or "")[:200] or None if kind == "added" else None,
                        clean(r.get("existing_title"), 120) or None if kind == "existing" else None,
                        kind,
                        t,
                        t,
                    ),
                )
                if cur.rowcount != 1:
                    continue  # recorded before (a rerun): never told twice
                row_id = int(cur.lastrowid)
            out[kind].append(
                {
                    "event_id": row_id,
                    "key": key,
                    "item_key": e["item_key"],
                    "title": e["title"],
                    "date": e["date"],
                    "start": e["start"],
                    "all_day": e["all_day"],
                    "alarms": alarms if kind == "added" else [],
                    "external_id": str(r.get("external_id") or "") or None,
                }
            )
    if out["added"]:
        db.audit(
            "coordinator",
            "school.calendar",
            "added",
            entity=f"school_issue:{issue['issue_id']}",
            metadata={"child": p["child"], "n": len(out["added"])},
        )
    return out


def _cal_when(ev: dict) -> str:
    if ev.get("all_day"):
        d = date.fromisoformat(ev["date"])
        return f"{d:%a %b} {d.day}"
    st = datetime.fromisoformat(ev["start"])
    return f"{st:%a %b} {st.day} {st:%H:%M}"


def _alerts_label(ev: dict) -> str:
    from agent_harbor import school_calendar as C

    all_day = bool(ev.get("all_day"))
    return C.alarm_text(ev.get("alarms") or [], all_day, ev.get("date") if all_day else ev.get("start"))


def calendar_hash(brief_id: int, keys: list[str]) -> str:
    raw = json.dumps({"brief": brief_id, "keys": sorted(keys), "op": "undo_calendar"}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _over_push_cap(db, p, now, tz) -> bool:
    from agent_harbor.awareness import attention as A

    try:
        hour, day = A.push_counts(db, p["person"], now, tz)
        mh, md = A._caps(db, p["person"], p["scope"])
    except Exception:  # noqa: BLE001 - no attention tables: no cap
        return False
    return hour >= mh or day >= md


def record_undo(co, spec: dict, ok: bool, report: dict) -> None:
    """The worker removed (or tried to remove) the events of one brief: mark them, tell him."""
    from agent_harbor.agents import pilot_says
    from agent_harbor.awareness import attention as A

    db = co.db
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    bid = args.get("brief_id")
    p = profile(db, spec["person"], spec["scope"], str(args.get("child") or ""))
    if p is None or not isinstance(bid, int):
        return
    gone, failed = 0, 0
    results = report.get("results") if ok and isinstance(report.get("results"), list) else []
    t = db.now()
    for r in results:
        if not isinstance(r, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(r.get("key") or "")):
            continue
        if r.get("state") == "removed":
            with db.tx() as c:
                n = c.execute(
                    "UPDATE school_calendar_event SET state='removed', updated_at=? WHERE child_id=? AND"
                    " brief_id=? AND record_key=? AND state='added'",
                    (t, p["child_id"], bid, r["key"]),
                ).rowcount
            gone += n
        else:
            failed += 1
    left = db.one(
        "SELECT COUNT(*) FROM school_calendar_event WHERE child_id=? AND brief_id=? AND state='added'",
        (p["child_id"], bid),
    )[0]
    if gone and not left:
        text = f"Removed {gone} school event(s) of {p['display_name']} from the family calendar."
    elif gone:
        text = (
            f"Removed {gone} school event(s) of {p['display_name']}; {left} could not be removed. "
            "Remove them by hand in the Family calendar."
        )
    else:
        why = clean(report.get("why"), 150) if ok else "the worker step failed"
        text = f"Could not remove {p['display_name']}'s school events: {why or 'nothing was removed'}."
    b = db.one("SELECT body FROM school_brief WHERE brief_id=?", (bid,))
    if b is not None:
        body = _j(b["body"], {})
        calb = body.get("calendar") or {}
        calb["state"] = "removed" if gone and not left else "added"
        body["calendar"] = calb
        with db.tx() as c:
            c.execute(
                "UPDATE school_brief SET body=?, updated_at=? WHERE brief_id=?",
                (json.dumps(body, ensure_ascii=False), t, bid),
            )
    db.audit(
        "coordinator",
        "school.calendar",
        "undo",
        entity=f"school_brief:{bid}",
        metadata={"removed": gone, "failed": failed, "left": left},
    )
    chat = A.chat_for(db, p["person"], co.cfg)
    if chat is None:
        return
    with db.tx():
        thread, conv = A.place(db, chat)
        db.enqueue_outbound(chat, thread, pilot_says(text), conv, None, f"{OUT_KIND}undo:{bid}")


def _stale_days(db, person, scope) -> int:
    from agent_harbor.awareness import attention as A

    v = A.setting(db, person, scope, "school.stale_days", 14)
    return int(v) if isinstance(v, int) and not isinstance(v, bool) else 14


def _progression(db, p, report: dict, today: date, now: datetime) -> str | None:
    enr = enrollment(db, p["child_id"])
    up = enrollment(db, p["child_id"], "upcoming")
    if enr is None:
        return None
    upd = report.get("upcoming") or {}
    links = [u for u in upd.get("links") or [] if isinstance(u, str)]
    # only hrefs the worker saw on the school's own pages (it reports nothing else, never a URL made
    # by editing digits), and only on the school's own site
    known = [s["url"] for s in sources(db, p["child_id"]) if s["url"]]
    links = [u for u in links if known and D.same_site(u, D.host_of(known[0]))]
    issues = []
    for i in upd.get("issues") or []:
        try:
            idate = date.fromisoformat(i["issue_date"]) if i.get("issue_date") else None
            ld = date.fromisoformat(i["listed_date"]) if i.get("listed_date") else None
            wd = date.fromisoformat(i["written_date"]) if i.get("written_date") else None
        except (ValueError, TypeError, KeyError):
            continue
        cand = D.Candidate(str(i.get("url")), "", 0, "", ld, None, True, links[0] if links else "")
        issues.append(
            D.Issue(
                str(i.get("url")),
                str(i.get("sha256") or ""),
                0,
                idate,
                list(i.get("school_years") or []),
                True,
                cand,
                written_date=wd,  # review r3: only a written year (or named school year) proves it
            )
        )
    pr = D.progression(
        today=today,
        active_year=enr["academic_year"],
        upcoming_grade=up["grade"] if up else None,
        upcoming_links=links,
        upcoming_issues=issues,
    )
    t = db.now()
    if pr.action == "activate" and up is not None:
        ev = _j(up["evidence"], []) + [{"kind": "verified", **pr.evidence, "at": t}]
        with db.tx() as c:
            c.execute(
                "UPDATE child_enrollment SET status='past', effective_to=?, updated_at=? WHERE "
                "enrollment_id=?",
                ((today - timedelta(days=1)).isoformat(), t, enr["enrollment_id"]),
            )
            c.execute(
                "UPDATE child_enrollment SET status='active', effective_from=?, evidence=?, verified_at=?, "
                "updated_at=?"
                " WHERE enrollment_id=?",
                (today.isoformat(), json.dumps(ev), t, t, up["enrollment_id"]),
            )
            nxt = D.next_year(up["academic_year"])
            c.execute(
                "INSERT OR IGNORE INTO child_enrollment (child_id, person, scope, academic_year, grade, "
                "status, evidence,"
                " created_at, updated_at) VALUES (?,?,?,?,?, 'upcoming', '[]', ?, ?)",
                (
                    p["child_id"],
                    p["person"],
                    p["scope"],
                    nxt,
                    str(int(up["grade"]) + 1) if str(up["grade"]).isdigit() else up["grade"],
                    t,
                    t,
                ),
            )
            # the old grade's page and archive stay as history (paused), the new page is bound
            c.execute(
                "UPDATE school_source SET status='paused', note='previous grade (history)', updated_at=?"
                " WHERE child_id=? AND enrollment_id=?",
                (t, p["child_id"], enr["enrollment_id"]),
            )
            c.execute(
                "INSERT INTO school_source (child_id, enrollment_id, person, scope, kind, url, status, "
                "note, created_at,"
                " updated_at) VALUES (?,?,?,?, 'grade_page', ?, 'active', 'found in the school "
                "navigation', ?, ?)",
                (p["child_id"], up["enrollment_id"], p["person"], p["scope"], pr.evidence["page"], t, t),
            )
        _notice(
            db,
            p,
            "review",
            f"{p['display_name']} now follows grade {up['grade']} ({up['academic_year']}): {pr.reason}.",
            f"activate:{up['academic_year']}",
            now,
        )
    elif pr.action == "review":
        _notice(
            db,
            p,
            "review",
            f"{p['display_name']}: {pr.reason}.",
            f"review:{enr['academic_year']}:{pr.reason[:40]}",
            now,
        )
    return pr.action


def _brief(
    co, p, enr, issue, items, changes, report, prev_issue, now, tz, task_id, model, cost, cal=None
) -> int:
    """The per-child brief: render, tracker items, proposals, then send or hold."""
    from agent_harbor import action_tracker as AT

    db = co.db
    cal = cal or {}
    cal_by_item = {e["item_key"]: e for e in (cal.get("added") or []) + (cal.get("existing") or [])}
    today = now.astimezone(ZoneInfo(tz)).date()
    new_keys = set(changes.get("new") or [])
    changed = {c["key"]: c.get("was") for c in changes.get("changed") or []}
    weather = []
    tracker = {"items": []}  # 0117 I2 fix e: S4 is real; an item it refused is counted, not hidden
    proposals = []
    for it in items:
        w = _weather_line(db, p, it, today)
        if w:
            weather.append(w)
        if it["propose"] == "none" or it["section"] not in D.ACTIONABLE:
            continue
        refs = [
            {
                "source": "school_issue",
                "issue_id": int(issue["issue_id"]),
                "cite": it["cite"],
                "url": issue["url"],
                "sha256": issue["sha256"],
            }
        ]
        ev = cal_by_item.get(it["key"]) if it["propose"] == "calendar_event" else None
        if ev is not None:  # S1b: the tracker item points at the calendar event
            refs.append({"kind": "calendar_event", "id": ev["key"][:16]})
        try:
            r = AT.create(
                db,
                p["person"],
                p["scope"],
                title=clean(f"{p['display_name']}: {it['text']}", 200),
                requester=p["person"],
                item_owner=p["person"],
                origin="school",
                origin_ref=f"school:{p['child']}:{issue['issue_id']}:{it['key']}",
                due_at=it.get("date"),
                due_tz=tz,
                next_step=(
                    "in the family calendar"
                    if ev is not None
                    else {
                        "reminder": "approve the reminder on the brief",
                        "calendar_event": "add to the calendar",
                        "track": "fill in, return or pay",
                    }.get(it["propose"], "")
                ),
                source_refs=refs,
                created_by="school",
            )
        except Exception as e:  # noqa: BLE001 - the tracker is S4's; the brief still goes out
            r = Result(False, f"tracker error: {type(e).__name__}", {}, True)
        tracker["items"].append(
            {"key": it["key"], "cite": it["cite"], "ok": r.ok, "item_id": (r.data or {}).get("item_id")}
        )
        if ev is not None and r.ok and (r.data or {}).get("item_id") is not None:
            with db.tx() as c:
                c.execute(
                    "UPDATE school_calendar_event SET tracker_item_id=?, updated_at=? WHERE event_id=?",
                    (int(r.data["item_id"]), db.now(), ev["event_id"]),
                )
        when = _reminder_when(it, tz) if it["propose"] == "reminder" else None
        if when is not None and when > now:
            proposals.append(
                {
                    "type": "reminder",
                    "text": clean(f"{p['display_name']}: {it['text']}", 200),
                    "when": when.isoformat(),
                    "cite": it["cite"],
                    "key": it["key"],
                    "state": "proposed",
                }
            )
    body = {
        "child": p["child"],
        "display_name": p["display_name"],
        "grade": enr["grade"] if enr else None,
        "academic_year": enr["academic_year"] if enr else None,
        "issue": {
            "issue_id": issue["issue_id"],
            "filename": issue["filename"],
            "url": issue["url"],
            "sha256": issue["sha256"],
            "issue_date": issue["issue_date"],
            "listed_date": issue["listed_date"],
        },
        "items": items,
        "weather": weather[:3],
        "tracker": tracker,
        "proposals": proposals,
        "replaced": issue["supersedes_issue_id"] is not None,
    }
    if cal.get("added") or cal.get("existing") or cal.get("failed"):
        body["calendar"] = {
            "state": "added" if cal.get("added") else "none",
            "added": [
                {
                    "key": e["key"],
                    "title": e["title"],
                    "when": _cal_when(e),
                    "alerts": _alerts_label(e),
                }
                for e in cal.get("added") or []
            ],
            "existing": len(cal.get("existing") or []),
            "failed": len(cal.get("failed") or []),
            "alarms": cal.get("alarms"),
        }
    t = db.now()
    first = (
        db.one(
            "SELECT 1 FROM school_brief WHERE child_id=? AND kind='brief' AND status IN ('sent','held')",
            (p["child_id"],),
        )
        is None
    )
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO school_brief (caller, scope, owner, person, child_id, issue_id, "
            "previous_issue_id, kind, status,"
            " body, changes, task_id, model, cost_usd, created_at, updated_at) VALUES (?,?,?,?,?,?,?, "
            "'brief', 'draft',"
            " ?, ?, ?, ?, ?, ?, ?)",
            (
                p["caller"],
                p["scope"],
                p["owner"],
                p["person"],
                p["child_id"],
                issue["issue_id"],
                prev_issue["issue_id"]
                if prev_issue is not None and prev_issue["issue_id"] != issue["issue_id"]
                else None,
                json.dumps(body, ensure_ascii=False),
                json.dumps(
                    {"new": sorted(new_keys), "changed": changed, "overdue": changes.get("overdue") or []},
                    ensure_ascii=False,
                ),
                task_id,
                model,
                cost if isinstance(cost, (int, float)) else None,
                t,
                t,
            ),
        )
        bid = int(cur.lastrowid)
        c.execute(
            "UPDATE school_issue SET status='briefed', updated_at=? WHERE issue_id=?", (t, issue["issue_id"])
        )
        if cal.get("added"):
            c.execute(
                f"UPDATE school_calendar_event SET brief_id=?, updated_at=? WHERE event_id IN "
                f"({','.join('?' * len(cal['added']))})",
                (bid, t, *[e["event_id"] for e in cal["added"]]),
            )
    if not _switch_on():
        return bid
    hold = first or _quiet(db, p, now, tz)
    if not hold and (body.get("calendar") or {}).get("added") and _over_push_cap(db, p, now, tz):
        hold = True  # S1b: the calendar note respects the push caps (out at the next 07:40)
    if hold:
        until = next_hold(now, tz)
        with db.tx() as c:
            c.execute(
                "UPDATE school_brief SET status='held', held_until=?, updated_at=? WHERE brief_id=?",
                (until.isoformat(), t, bid),
            )
    else:
        send(co, bid)
    return bid


def _quiet(db, p, now, tz) -> bool:
    from agent_harbor.awareness import attention as A

    return A.quiet_now(db, p["person"], p["scope"], now, tz)


def next_hold(now: datetime, tz: str) -> datetime:
    """The next 07:40 local after `now`."""
    z = ZoneInfo(tz)
    loc = now.astimezone(z)
    at = datetime.combine(loc.date(), HOLD_AT).replace(tzinfo=z)
    return (at if loc < at else at + timedelta(days=1)).astimezone(UTC)


# ---- render and send --------------------------------------------------------------------------------

HEAD = {
    "news": "News",
    "events": "Dates",
    "supplies": "To bring",
    "forms": "Forms",
    "payments": "Payments",
    "deadlines": "Deadlines",
}


def render(body: dict, changes: dict) -> str:
    new = set(changes.get("new") or [])
    changed = changes.get("changed") or {}
    iss = body.get("issue") or {}
    when = iss.get("issue_date") or iss.get("listed_date") or ""
    lines = [
        f"School: {body.get('display_name')} (grade {body.get('grade')}, {body.get('academic_year')})",
        f"Newsletter {when[:10]}"
        + (" (replaced: a new version of the same file)" if body.get("replaced") else ""),
    ]
    for sec in D.SECTIONS:
        its = [i for i in body.get("items") or [] if i["section"] == sec]
        if not its:
            continue
        lines.append("")
        lines.append(HEAD[sec])
        for i in its:
            tag = (
                " (new)"
                if i["key"] in new
                else (f" (changed, was {changed[i['key']]})" if i["key"] in changed else "")
            )
            d = f"{i['date']}: " if i.get("date") else ""
            flag = " [check: class not sure]" if i.get("applies") in ("unknown", "class") else ""
            lines.append(f"- {d}{i['text']}{tag}{flag} ({_cite_label(i)})")
    over = changes.get("overdue") or []
    if over:
        lines.append("")
        lines.append("Overdue from the last issue")
        for o in over[:5]:
            lines.append(
                f"- {o.get('date')}: {clean(o.get('text'))} "
                f"({_cite_label(o) if o.get('cite') else 'last issue'})"
            )
    if body.get("weather"):
        lines.append("")
        lines += [f"- {w}" for w in body["weather"]]
    calb = body.get("calendar") or {}
    if calb.get("added") or calb.get("existing") or calb.get("failed"):
        lines.append("")
        if calb.get("added"):
            gone = calb.get("state") == "removed"
            lines.append(
                "Removed again from the family calendar:" if gone else "Added to the family calendar:"
            )
            for e in calb["added"]:
                lines.append(f"- {e['when']}: {e['title']} (alerts: {e['alerts']})")
            if calb.get("alarms") == "helper_too_old":
                lines.append("(no alerts yet: the calendar helper needs its 1.6.0 update)")
        if calb.get("existing"):
            lines.append(f"{calb['existing']} event(s) were already in the calendar; not added again.")
        if calb.get("failed"):
            lines.append(f"{calb['failed']} event(s) could not be added to the calendar.")
    props = body.get("proposals") or []
    if props:
        lines.append("")
        lines.append("Reminders I can set (tap to approve):")
        for n, pr in enumerate(props, 1):
            lines.append(
                f"{n}. {pr['text']} at {pr['when'][:16].replace('T', ' ')} "
                f"({'p. ' + pr['cite'][1:] if pr['cite'].startswith('p') else pr['cite']})"
            )
    tr = body.get("tracker") or {}
    missed = [i for i in tr.get("items") or [] if not i.get("ok")]
    if missed:
        lines.append("")
        lines.append(f"{len(missed)} action(s) could not be added to the action tracker (/actions).")
    if not body.get("items"):
        lines.append("")
        lines.append("Nothing in it that needs you.")
    return "\n".join(lines)


def markup(brief_id: int, body: dict) -> dict | None:
    props = body.get("proposals") or []
    row = [
        {
            "text": f"Remind me {n}",
            "callback_data": f"{CB}r:{brief_id}:{n}:{proposal_hash(brief_id, n, pr)[:12]}",
        }
        for n, pr in enumerate(props, 1)
        if pr.get("state") == "proposed"
    ]
    rows = [row[i : i + 3] for i in range(0, len(row), 3)]
    calb = body.get("calendar") or {}
    if calb.get("state") == "added" and calb.get("added"):
        h = calendar_hash(brief_id, [e["key"] for e in calb["added"]])[:12]
        rows.append([{"text": "Undo calendar", "callback_data": f"{CB}u:{brief_id}:{h}"}])
    if not rows:
        return None
    return {"inline_keyboard": rows}


def remaining_markup(db, data: str) -> dict | None:
    """The card's buttons after a tap (the used one gone)."""
    m = re.fullmatch(r"sch:[ru]:(\d+):(?:\d+:)?[0-9a-f]{12}", str(data or ""))
    b = db.one("SELECT brief_id, body FROM school_brief WHERE brief_id=?", (int(m.group(1)),)) if m else None
    return markup(int(b["brief_id"]), _j(b["body"], {})) if b is not None else None


def send(co, brief_id: int) -> int | None:
    """Post one brief (held or draft) once."""
    from agent_harbor.agents import pilot_says
    from agent_harbor.awareness import attention as A

    db = co.db
    b = db.one("SELECT * FROM school_brief WHERE brief_id=?", (brief_id,))
    if b is None or b["kind"] != "brief" or b["status"] not in ("draft", "held"):
        return None
    chat = A.chat_for(db, b["person"], co.cfg)
    if chat is None:
        return None
    body = _j(b["body"], {})
    text = render(body, _j(b["changes"], {}))
    with db.tx() as c:
        thread, conv = A.place(db, chat)
        oid = db.enqueue_outbound(
            chat,
            thread,
            pilot_says(text),
            conv,
            None,
            f"{OUT_KIND}{brief_id}",
            reply_markup=markup(brief_id, body),
        )
        c.execute(
            "UPDATE school_brief SET status='sent', sent_at=?, updated_at=? WHERE brief_id=? AND status IN "
            "('draft','held')",
            (db.now(), db.now(), brief_id),
        )
    db.audit("coordinator", "school.brief", "sent", entity=f"school_brief:{brief_id}")
    return oid


def release_held(co, now: datetime) -> int:
    """Held briefs whose time has come, outside quiet hours (called every 60 s from the attention
    producer slot; switch `school`)."""
    db = co.db
    n = 0
    for b in db.query(
        "SELECT * FROM school_brief WHERE kind='brief' AND status='held' AND held_until IS NOT NULL AND "
        "held_until<=?",
        (now.astimezone(UTC).isoformat(),),
    ):
        tz = _tz(db, b["person"], b["scope"], co.cfg)
        if _quiet(db, b, now, tz):
            continue
        if send(co, int(b["brief_id"])) is not None:
            n += 1
    return n


# ---- the approval card ([Remind me n]) ----------------------------------------------------------------


def is_callback(data: str | None) -> bool:
    return isinstance(data, str) and data.startswith(CB)


def on_tap(service, uid, chat_id, chat_type, data: str) -> tuple[str, bool]:
    """[Remind me n]: the scope owner only, in his private chat, the proposal's hash, single use.
    The approved reminder is an engine `remind` job (a Telegram reminder at the proposed time)."""
    from agent_harbor.engine.store import EngineStore, JobSpec

    if re.fullmatch(r"sch:u:\d+:[0-9a-f]{12}", str(data or "")):
        return _tap_undo(service, uid, chat_type, data)
    m = re.fullmatch(r"sch:r:(\d+):(\d+):([0-9a-f]{12})", str(data or ""))
    if m is None:
        return "Unknown button.", False
    db = service.db
    bid, n, h = int(m.group(1)), int(m.group(2)), m.group(3)
    b = db.one("SELECT * FROM school_brief WHERE brief_id=?", (bid,))
    if b is None:
        return "That brief is gone.", False
    from agent_harbor.awareness import attention as A

    owner_chat = A.chat_for(db, b["person"], service.cfg)
    if uid is None or owner_chat is None or int(uid) != int(owner_chat) or chat_type != "private":
        return "Only the owner can approve this, in the private chat.", False
    body = _j(b["body"], {})
    props = body.get("proposals") or []
    if not (1 <= n <= len(props)):
        return "Unknown reminder.", False
    pr = props[n - 1]
    if proposal_hash(bid, n, pr)[:12] != h:
        return "This card changed; nothing was set.", False
    if pr.get("state") != "proposed":
        return "Already handled.", False
    if not _switch_on():
        return "The school brief is switched off.", False
    when = datetime.fromisoformat(pr["when"])
    if when <= _clock(db):
        pr["state"] = "expired"
        with db.tx() as c:
            c.execute(
                "UPDATE school_brief SET body=?, updated_at=? WHERE brief_id=?",
                (json.dumps(body, ensure_ascii=False), db.now(), bid),
            )
        return "Too late for that reminder.", False
    tz = _tz(db, b["person"], b["scope"], service.cfg)
    jid = EngineStore(
        db
    ).create_job(
        JobSpec(
            caller=b["caller"],
            scope=b["scope"],
            owner=b["owner"],
            creator=b["person"],  # the person who approved it (review r1 minor; family phase)
            kind="remind",
            title=pr["text"][:200],
            schedule=f"at {when.astimezone(UTC).isoformat()}",
            tz=tz,
            brief=pr["text"][:500],
        )
    )
    pr["state"] = "approved"
    pr["job_id"] = jid
    with db.tx() as c:
        c.execute(
            "UPDATE school_brief SET body=?, updated_at=? WHERE brief_id=?",
            (json.dumps(body, ensure_ascii=False), db.now(), bid),
        )
    db.audit(
        "telegram",
        "school.reminder",
        "approved",
        entity=f"school_brief:{bid}",
        metadata={"n": n, "job_id": jid},
    )
    return f"Reminder set for {when.astimezone(ZoneInfo(tz)):%a %b %d %H:%M}.", True


def _tap_undo(service, uid, chat_type, data: str) -> tuple[str, bool]:
    """[Undo calendar]: the scope owner only, private chat, the card's hash, single use. A worker
    step removes only the events S1b added for this brief (harbor-mac checks their harbor URL)."""
    from agent_harbor.awareness import attention as A

    m = re.fullmatch(r"sch:u:(\d+):([0-9a-f]{12})", str(data or ""))
    db = service.db
    bid, h = int(m.group(1)), m.group(2)
    b = db.one("SELECT * FROM school_brief WHERE brief_id=?", (bid,))
    if b is None:
        return "That brief is gone.", False
    owner_chat = A.chat_for(db, b["person"], service.cfg)
    if uid is None or owner_chat is None or int(uid) != int(owner_chat) or chat_type != "private":
        return "Only the owner can undo this, in the private chat.", False
    body = _j(b["body"], {})
    calb = body.get("calendar") or {}
    keys = [e.get("key") for e in calb.get("added") or []]
    if not keys or calendar_hash(bid, keys)[:12] != h:
        return "This card changed; nothing was removed.", False
    if calb.get("state") != "added":
        return "Already handled.", False

    class _Stop(Exception):
        pass

    # Single use: re-read the state, queue and mark 'undo_requested' in ONE transaction (tx is
    # re-entrant, _enqueue runs inside it), so a second quick tap sees the new state.
    try:
        with db.tx() as c:
            row = c.execute("SELECT body FROM school_brief WHERE brief_id=?", (bid,)).fetchone()
            body = _j(row["body"] if row is not None else None, {})
            calb = body.get("calendar") or {}
            if calb.get("state") != "added":
                raise _Stop("Already handled.")
            p = c.execute("SELECT * FROM child_profile WHERE child_id=?", (b["child_id"],)).fetchone()
            n = c.execute(
                "SELECT COUNT(*) FROM school_calendar_event WHERE brief_id=? AND state='added'", (bid,)
            ).fetchone()[0]
            if p is None or not n:
                raise _Stop("Nothing to remove.")
            try:
                tid = _enqueue(
                    db, service.cfg, p, run_id=None, why="undo", extra={"mode": "undo", "brief_id": bid}
                )
            except Exception as e:  # noqa: BLE001
                raise _Stop(f"Could not start the undo: {type(e).__name__}.") from e
            calb["state"] = "undo_requested"
            body["calendar"] = calb
            c.execute(
                "UPDATE school_brief SET body=?, updated_at=? WHERE brief_id=?",
                (json.dumps(body, ensure_ascii=False), db.now(), bid),
            )
    except _Stop as e:
        return str(e), False
    db.audit(
        "telegram",
        "school.calendar",
        "undo_requested",
        entity=f"school_brief:{bid}",
        metadata={"task_id": tid},
    )
    return f"Removing {n} event(s) from the family calendar.", True


# ---- status, attention, summary ---------------------------------------------------------------------


def status(c, person: str, scope: str, *, child: str | None = None) -> Result:
    rows = [r for r in profiles(c, person, scope) if child in (None, r["child"])]
    if not rows:
        return Result(False, "no school profile yet" if child is None else f"no school profile for {child}")
    lines, data = [], {"children": []}
    for p in rows:
        enr = enrollment(c, p["child_id"])
        up = enrollment(c, p["child_id"], "upcoming")
        job = (
            _one(c, "SELECT status, last_run_at FROM job WHERE job_id=?", (p["job_id"],))
            if p["job_id"]
            else None
        )
        last = _latest_issue(c, p["child_id"], ("extracted", "briefed", "unreadable"))
        brief = _one(
            c,
            "SELECT * FROM school_brief WHERE child_id=? AND kind='brief' ORDER BY brief_id DESC LIMIT 1",
            (p["child_id"],),
        )
        srcs = sources(c, p["child_id"])
        lines.append(
            f"{p['display_name']}: grade {enr['grade'] if enr else '?'} "
            f"({enr['academic_year'] if enr else '?'})"
            + (
                f", next grade {up['grade']} ({up['academic_year']}, "
                f"{'verified' if up['verified_at'] else 'not verified yet'})"
                if up
                else ""
            )
            + f"; job {job['status'] if job else 'none'}"
        )
        for s in srcs:
            if s["kind"] in ("grade_page", "newsletter_archive"):
                lines.append(f"  {s['kind']} {s['status']} {s['url']} (last ok {s['last_ok_at'] or 'never'})")
        lines.append(
            "  last issue: "
            + (
                f"{last['issue_date'] or last['listed_date'] or '?'} {last['filename'] or ''} sha256 "
                f"{last['sha256'][:12]}"
                if last
                else "none yet"
            )
        )
        lines.append(
            "  last brief: " + (f"{brief['status']} {brief['created_at'][:16]}" if brief else "none yet")
        )
        data["children"].append(
            {
                "child": p["child"],
                "grade": enr["grade"] if enr else None,
                "job": job["status"] if job else None,
            }
        )
    return Result(True, "\n".join(lines), data)


def attention_signals(co, now) -> list:
    """Producer `school` (60 s, switch `school`): status notices as signals; also releases held
    briefs whose 07:40 has come (the only 60 s slot this package has)."""
    from agent_harbor.awareness import attention as A

    try:
        release_held(co, now)
    except Exception:  # noqa: BLE001
        log.exception("school: releasing held briefs failed")
    db = co.db
    since = (now - timedelta(days=NOTICE_DEDUPE_DAYS)).astimezone(UTC).isoformat()
    out = []
    for r in db.query(
        "SELECT b.*, p.display_name, p.child FROM school_brief b JOIN child_profile p ON "
        "p.child_id=b.child_id"
        " WHERE b.kind='status_notice' AND b.status='draft' AND b.created_at>=? ORDER BY b.brief_id LIMIT 20",
        (since,),
    ):
        text = clean(
            _j(r["body"], {}).get("text") or f"{r['display_name']}: school notice ({r['notice']})", 280
        )
        out.append(
            A.Signal(
                caller=r["caller"],
                scope=r["scope"],
                owner=r["owner"],
                person=r["person"],
                source="school",
                category=f"school:{r['notice']}",
                ref=f"school_brief:{r['brief_id']}",
                title=text,
                urgency="today",
                why=f"school {r['notice']} notice",
                dedupe_key=f"school:notice:{r['brief_id']}",
            )
        )
    if out:  # handed to the attention policy once (run_producers submits them right away)
        ids = [int(s.ref.split(":", 1)[1]) for s in out]
        with db.tx() as c:
            c.execute(
                f"UPDATE school_brief SET status='sent', sent_at=?, updated_at=? WHERE brief_id IN"
                f" ({','.join('?' * len(ids))}) AND status='draft'",
                (db.now(), db.now(), *ids),
            )
    return out


def summary_items(c, person: str, scope: str, kind: str, now, tz: str) -> list[dict]:
    """Dated school items from each child's last brief: today (and this week for the week
    summary). DB only."""
    out = []
    z = ZoneInfo(tz)
    today = now.astimezone(z).date()
    horizon = today + timedelta(days=7 if kind == "week" else 1)
    for p in profiles(c, person, scope):
        b = _one(
            c,
            "SELECT * FROM school_brief WHERE child_id=? AND kind='brief' AND status IN ('sent','held')"
            " ORDER BY brief_id DESC LIMIT 1",
            (p["child_id"],),
        )
        if b is None:
            continue
        for n, it in enumerate(_j(b["body"], {}).get("items") or []):
            if not it.get("date") or it.get("section") not in D.ACTIONABLE:
                continue
            try:
                d = date.fromisoformat(it["date"])
            except ValueError:
                continue
            if today <= d <= horizon:
                section = (
                    ("deadlines" if kind == "week" else "prep")
                    if it["section"] in ("deadlines", "forms", "payments", "supplies")
                    else "coming"
                )
                out.append(
                    {
                        "ref": f"school:{b['brief_id']}:{n}",
                        "section": section,
                        "text": clean(f"{p['display_name']} ({d:%a}): {it['text']}", 200),
                    }
                )
    return out[:10]


# ---- engine ops --------------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class StatusArgs(_Args):
    child: str | None = Field(
        default=None, max_length=40, description="Child slug (maya, stefanie); empty = all."
    )


class ChildArgs(_Args):
    child: str = Field(min_length=1, max_length=40, description="Child slug, e.g. maya or stefanie.")


ARGS: dict = {"school_status": StatusArgs, "school_brief_show": ChildArgs, "school_check": ChildArgs}


def _refused(text: str):
    from agent_harbor.engine.act import Refused

    return Refused(text)


def engine_op(desk, ctx, op: str, a):
    from agent_harbor import profile as PF

    db = desk.db
    with db.tx() as c:
        person = PF.person_of_scope(c, ctx.scope)
    if person is None:
        raise _refused(f"no person for scope {ctx.scope}")
    child = (getattr(a, "child", None) or "").lower() or None
    if op == "school_status":
        r = status(db, person, ctx.scope, child=child)
        return r.text, r.data
    if op == "school_brief_show":
        p = profile(db, person, ctx.scope, child or "")
        if p is None:
            raise _refused(f"no school profile for {child}")
        b = db.one(
            "SELECT * FROM school_brief WHERE child_id=? AND kind='brief' ORDER BY brief_id DESC LIMIT 1",
            (p["child_id"],),
        )
        if b is None:
            return f"No school brief for {p['display_name']} yet.", {"brief_id": None}
        return render(_j(b["body"], {}), _j(b["changes"], {})), {
            "brief_id": b["brief_id"],
            "status": b["status"],
        }
    if op == "school_check":
        if not _switch_on():
            raise _refused("the school brief is switched off")
        p = profile(db, person, ctx.scope, child or "")
        if p is None:
            raise _refused(f"no school profile for {child}")

        def run():
            r = check(
                db, person, ctx.scope, child=p["child"], cfg=getattr(getattr(desk, "co", None), "cfg", None)
            )
            return r.text, r.data, None, f"child_profile:{p['child_id']}"

        return {"payload": {"child": p["child"], "at": db.now()}, "decision": "tell", "run": run}
    raise _refused(f"{op} is not a school operation")


# ---- preview / worker -------------------------------------------------------------------------------


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """Worker side (worker/preview_runner): the check (school_worker.check). deliver "telegram":
    text = the report as JSON for `preview_delivered`; deliver "preview": a readable draft."""
    from agent_harbor.role_seam import worker_attr

    # Rule 1 (0117 I2 fix h): school_worker is worker-only (fetch, PDF tools, vision session)
    data = eng.get("data") if isinstance(eng.get("data"), dict) else {}
    if data.get("mode") == "undo":  # S1b [Undo calendar]
        if eng.get("deliver") != DELIVER:
            return {"model_run": False, "model": None, "cost_usd": None, "text": "undo runs only for real"}
        rep = worker_attr("agent_harbor.school_worker", "calendar_undo")(data)
        return {
            "model_run": False,
            "model": None,
            "cost_usd": None,
            "text": json.dumps(rep, ensure_ascii=False),
        }
    rep = worker_attr("agent_harbor.school_worker", "check")(cfg, eng, tick)
    out = {
        "model_run": rep.get("model_run") is True,
        "model": rep.get("model"),
        "cost_usd": rep.get("cost_usd"),
    }
    if eng.get("deliver") == DELIVER:
        out["text"] = json.dumps(rep, ensure_ascii=False)
        return out
    out["text"] = preview_text(eng.get("data") or {}, rep)
    return out


def preview_text(data: dict, rep: dict) -> str:
    """The `preview school --child` file: sources, candidates with evidence, the chosen issue with
    its hash, and the draft brief (citations checked like the real step). Nothing stored."""
    lines = [f"school preview: {rep.get('child')} ({data.get('display_name')})"]
    if data.get("error"):
        return "\n".join(lines + [data["error"]])
    enr = data.get("enrollment") or {}
    lines.append(
        f"enrollment: grade {enr.get('grade')} {enr.get('academic_year')}; today {data.get('today')}"
    )
    lines.append("sources:")
    for s in rep.get("sources") or []:
        lines.append(
            f"  {s.get('kind')} {s.get('url')} ok={s.get('ok')} {s.get('error') or ''} "
            f"structure={s.get('structure')}"
        )
    lines.append(f"candidates: {len(rep.get('candidates') or [])}")
    for c in (rep.get("candidates") or [])[:15]:
        lines.append(
            f"  #{c.get('position')} {c.get('filename')} listed {c.get('listed_date')} file-date "
            f"{c.get('filename_date')}"
        )
    lines.append("fetched issues:")
    for i in rep.get("issues") or []:
        lines.append(
            f"  {i.get('filename')} issue_date {i.get('issue_date')} year {i.get('academic_year')} sha256 "
            f"{i.get('sha256')}"
        )
    lines.append(f"chosen: {rep.get('chosen')} ({rep.get('why')}); unchanged={rep.get('unchanged')}")
    if rep.get("upcoming", {}).get("links"):
        lines.append(f"upcoming grade links (official): {rep['upcoming']['links']}")
    mail_refs = {m["ref"] for m in data.get("mail") or []}
    cal_refs = {e["ref"] for e in data.get("calendar") or []}
    items, dropped = validate_items(
        rep.get("items"), pages=int(rep.get("pages") or 0), mail_refs=mail_refs, cal_refs=cal_refs
    )
    lines.append(f"draft brief: {len(items)} item(s), {dropped} dropped (no valid citation)")
    for it in items:
        lines.append(f"  [{it['section']}] {it.get('date') or ''} {it['text']} ({_cite_label(it)})")
    if data.get("child") and data.get("display_name"):
        from agent_harbor import school_calendar as C

        chosen = next((i for i in rep.get("issues") or [] if i.get("sha256") == rep.get("chosen")), {})
        try:
            now = datetime.fromisoformat(str(data.get("now")))
        except (TypeError, ValueError):
            now = datetime.now(UTC)
        evs, skipped = C.plan(
            items,
            person=str(data.get("person") or ""),
            scope=str(data.get("scope") or ""),
            child=data["child"],
            display_name=data["display_name"],
            issue_url=str(chosen.get("url") or ""),
            tz=str(data.get("tz") or "UTC"),
            now=now,
            known=data.get("calendar_known") or [],
            mates=data.get("mates") or [],
        )
        on = "on" if data.get("calendar_on") else "off (switch school_calendar)"
        lines.append(f"family calendar plan ({on}; nothing written in a preview): {len(evs)} event(s)")
        for e in evs:
            at = e["date"] if e["all_day"] else e["start"]
            lines.append(f"  {e['date']} {e['title']} alerts {C.alarm_text(e['alarms'], e['all_day'], at)}")
        for k in skipped:
            lines.append(f"  skipped: {k.get('text') or ''} ({k.get('reason')})")
    for e in rep.get("errors") or []:
        lines.append(f"error: {e}")
    lines.append(f"model {rep.get('model') or '-'} cost {rep.get('cost_usd') or 0}")
    return "\n".join(lines)
