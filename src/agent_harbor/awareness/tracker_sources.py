"""Tracker sources beyond the calendar, coordinator side (the design notes `sources`,
5.3 step 1; package A10, task 0090). DB only (CLAUDE.md Rule 1): this module never opens Mail's
store or the Drive folder and never runs a model. The readers are in `worker/tracker_sources.py`.

What it registers in `awareness.trackers` (the A9 seam):

- `mail`   {"senders": [...], "subject_has": [...], "max_results": 100}. At least one sender or
           subject word (a tracker never reads the whole inbox). Senders are an address, an
           "@domain" or a name word. Read on the worker through the Mail store reader.
           Optional "window_days" 8-400 (task 0105 L1): look that far back with
           `mail_store.search`; left out = the 7-day scan (kept out of the config when 7 or less,
           so existing configs are unchanged).
- `drive`  {"paths": ["My Drive/Casa/Remodel"], "account": "personal"}. 1-10 folder paths,
           each checked lexically here (relative, no `..`) and again by the Drive reader. Only
           those folders are listed (never their subfolders, never a search). The personal
           account only: work data is out of scope for trackers.
- `web`    {"job_ids": [4], "window_days": 365}. Existing web jobs, by id. Their results are read
           here from `web_check` / `web_document` (the worker never sees the database) and handed
           to the worker in the lease (`engine.source_data.web`); nothing is fetched for the tracker.
           A job of another scope or owner, or that is not a web job, is left out (`missing`).

Mail and Drive are the person's own accounts (review round 2, findings 2 and 8): they are accepted
only for a tracker whose scope is `personal:<person>` when that person owns the accounts
(`access.owns_accounts`, the one account map), and only from his own words, chat or command (never
a job or a hand-off: T3 text must not point a tracker at his mailbox or Drive; `personal=True`,
checked by `trackers.check_source_rights`). The same ownership
is checked again at every lease (`mail_lease` / `drive_lease`: an `error` there makes the worker
skip the source) and once more by the worker readers.

Every source here is "scoped": what it reads is already narrowed to what he named (his senders and
words, his folders, his jobs), so the kind prefilters (`trackers.PREFILTERS`, made for a whole
calendar) keep its candidates; his hints and the classifier still decide in or out.

Trust: mail subjects, Drive file names and web summaries are T3 (written by others or by a model
reading a stranger's page). Like calendar text they are fenced in every model prompt on the
worker, never shown outside the brief's data block, and a note they fed is `note_trust` T3.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from agent_harbor.awareness import access
from agent_harbor.awareness import trackers as TR

SCOPED_SOURCES = frozenset({"mail", "drive", "web"})
MAX_TERMS = 20
MAX_TERM = 100
MAIL_MAX_RESULTS = 200
MAIL_SCAN_DAYS = 7  # the Mail store scan's window; longer windows use mail_store.search
MAIL_MAX_DAYS = 400  # mail_store.SEARCH_MAX_DAYS (not imported: no connector on the coordinator)
MAX_PATHS = 10
MAX_JOBS = 10
WEB_ROWS_PER_JOB = 50  # web_check rows and web_document rows each, newest first
DRIVE_ACCOUNT_KEYS = tuple(k for k in access.DRIVE_ACCOUNTS if k not in access.WORK_ACCOUNTS)


def _owner_lease(name: str):
    def lease(c, t, scfg: dict, now: datetime) -> dict:
        if not access.owns_accounts(t["person"], t["scope"]):
            return {"error": f"{name} is not read for {t['scope']} (not the accounts' owner)"}
        if name == "drive" and scfg.get("account") not in access.personal_accounts(t["person"], t["scope"]):
            return {"error": "that Drive account is not read by trackers"}
        return {"ok": True, "person": t["person"]}

    lease.__name__ = f"{name}_lease"
    return lease


mail_lease = _owner_lease("mail")
drive_lease = _owner_lease("drive")


def _terms(v, what: str) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_TERMS:
        raise ValueError(f"{what} must be a list of up to {MAX_TERMS} words")
    out = []
    for x in v:
        if not isinstance(x, str) or not x.strip():
            continue
        s = " ".join(x.split())[:MAX_TERM]
        if s.casefold() not in {o.casefold() for o in out}:
            out.append(s)
    return out


def clean_mail(cfg: dict) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    senders = [s.casefold() for s in _terms(cfg.get("senders"), "senders")]
    subj = _terms(cfg.get("subject_has"), "subject_has")
    if not senders and not subj:
        raise ValueError("mail needs senders or subject_has (a tracker never reads the whole inbox)")
    n = cfg.get("max_results", 100)
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAIL_MAX_RESULTS:
        raise ValueError(f"mail max_results must be 1-{MAIL_MAX_RESULTS}")
    out = {"senders": senders, "subject_has": subj, "max_results": n}
    days = cfg.get("window_days", MAIL_SCAN_DAYS)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAIL_MAX_DAYS:
        raise ValueError(f"mail window_days must be 1-{MAIL_MAX_DAYS}")
    if days > MAIL_SCAN_DAYS:
        out["window_days"] = days
    return out


def _relpath(p: str) -> str:
    """The Drive reader's lexical rule (connectors/drive_folder.clean_relpath, not imported: the
    coordinator never loads a connector): relative, no `..`, `.` or empty parts. The reader checks
    it again, and on the real path, before any listing."""
    rel = p.strip().rstrip("/")
    if not rel or rel == "." or rel.startswith("/") or "\x00" in rel or "\\" in rel:
        raise ValueError(f"drive path must be a relative folder path: {p!r}")
    if any(part in ("..", ".", "") for part in rel.split("/")):
        raise ValueError(f"drive path may not contain '..' or empty parts: {p!r}")
    return rel


def clean_drive(cfg: dict) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    acct = cfg.get("account", "personal")
    if acct not in DRIVE_ACCOUNT_KEYS:
        raise ValueError("drive account must be 'personal' (work data is not read by trackers)")
    paths = cfg.get("paths")
    if not isinstance(paths, list) or not paths or len(paths) > MAX_PATHS:
        raise ValueError(f"drive needs paths: 1-{MAX_PATHS} folders, e.g. ['My Drive/Casa/Remodel']")
    out: list[str] = []
    for p in paths:
        if not isinstance(p, str) or not p.strip() or len(p) > 300:
            raise ValueError("each drive path must be a folder path of up to 300 characters")
        rel = _relpath(p)
        if rel not in out:
            out.append(rel)
    return {"paths": out, "account": acct}


def clean_web(cfg: dict) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    ids = cfg.get("job_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or len(ids) > MAX_JOBS
        or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)
    ):
        raise ValueError(f"web needs job_ids: 1-{MAX_JOBS} web job numbers")
    days = cfg.get("window_days", 365)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 1095:
        raise ValueError("web window_days must be 1-1095")
    return {"job_ids": sorted(set(ids)), "window_days": days}


def web_lease(c, t, scfg: dict, now: datetime) -> dict:
    """The web results the worker turns into candidates: only the listed jobs, only of the
    tracker's own scope and owner, only web jobs. From the tables; nothing is fetched."""
    from agent_harbor.db.repository import iso
    from agent_harbor.engine.web_path import is_web

    since = iso(now - timedelta(days=int(scfg.get("window_days") or 365)))
    jobs, missing, truncated = [], [], False
    for jid in scfg.get("job_ids") or []:
        job = c.execute("SELECT * FROM job WHERE job_id=?", (int(jid),)).fetchone()
        if job is None or job["scope"] != t["scope"] or job["owner"] != t["owner"] or not is_web(job):
            missing.append(int(jid))
            continue
        checks = c.execute(
            "SELECT run_id, outcome, title, summary, checked_at FROM web_check WHERE job_id=?"
            " AND scope=? AND outcome IN ('changed','first') AND checked_at >= ?"
            " ORDER BY checked_at DESC LIMIT ?",
            (int(jid), t["scope"], since, WEB_ROWS_PER_JOB + 1),
        ).fetchall()
        docs = c.execute(
            "SELECT doc_id, name, url, sha256, size, first_seen_at FROM web_document WHERE job_id=?"
            " AND scope=? AND first_seen_at >= ? ORDER BY first_seen_at DESC LIMIT ?",
            (int(jid), t["scope"], since, WEB_ROWS_PER_JOB + 1),
        ).fetchall()
        truncated = truncated or len(checks) > WEB_ROWS_PER_JOB or len(docs) > WEB_ROWS_PER_JOB
        jobs.append(
            {
                "job_id": int(jid),
                "title": TR.clean_title(job["title"], 60),
                "checks": [
                    {
                        "run_id": int(r["run_id"]),
                        "outcome": r["outcome"],
                        "title": TR.clean_title(r["title"], 120),
                        "summary": TR.clean_title(r["summary"], 200),
                        "at": r["checked_at"],
                    }
                    for r in checks[:WEB_ROWS_PER_JOB]
                ],
                "docs": [
                    {
                        "doc_id": int(r["doc_id"]),
                        "name": TR.clean_title(r["name"], 120),
                        "url": str(r["url"] or "")[:300],
                        "sha256": str(r["sha256"] or "")[:64],
                        "size": r["size"],
                        "at": r["first_seen_at"],
                    }
                    for r in docs[:WEB_ROWS_PER_JOB]
                ],
            }
        )
    return {"jobs": jobs, "missing": missing, "truncated": truncated, "since": since, "until": iso(now)}


def _scoped(fn):
    """A kind prefilter that keeps candidates of a scoped source (see the module docstring)."""

    def keep_scoped(cand: dict, tracker: dict, tz) -> str | None:
        if cand.get("source") in SCOPED_SOURCES:
            return None
        return fn(cand, tracker, tz)

    keep_scoped.__wrapped__ = fn  # type: ignore[attr-defined]
    return keep_scoped


def register() -> None:
    TR.register_source(
        TR.SourceDef(
            "mail",
            {"senders": [], "subject_has": [], "max_results": 100},
            clean_mail,
            "A10",
            lease=mail_lease,
            personal=True,
        )
    )
    TR.register_source(
        TR.SourceDef(
            "drive",
            {"paths": [], "account": "personal"},
            clean_drive,
            "A10",
            lease=drive_lease,
            personal=True,
        )
    )
    TR.register_source(
        TR.SourceDef("web", {"job_ids": [], "window_days": 365}, clean_web, "A10", lease=web_lease)
    )
    for kind in TR.KINDS:
        cur = TR.PREFILTERS.get(kind, TR._prefilter_generic)
        if getattr(cur, "__wrapped__", None) is None:
            TR.PREFILTERS[kind] = _scoped(cur)


register()
