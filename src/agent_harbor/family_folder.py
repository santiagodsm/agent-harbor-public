"""Family Folder bridge with Andrea's assistant (task 0140 WP9; NIGHT_HANDOFF_2026-11-15 section
3b; CHAT_EXPERIENCE_DESIGN 10.1 probe 9).

Folder: owner@example.com "My Drive/Family Folder" (a few Markdown files; README.md holds the
rules). An example bridge to a second assistant, with example names.
Backend `mini_drive` (default): the MINI WORKER reads and writes it
through Drive for desktop (folder "Available offline", venv python with Full Disk Access), every
file operation in a child process with a 20 s timeout (family_folder_local); never the coordinator.
The claude.ai Drive connector (family_folder_drive) is the fallback reader and confirms that a
local write reached Drive.

Coordinator side (this module; plain code, no model, no process, no network: CLAUDE.md Rule 1):

- Hook `family_folder` (every 60 s, switch `family_folder`): at most ONE worker step open at a
  time, in this order: pending writes, a classify batch, the day-one catch-up, the monthly prune,
  else the watch check when due (every 10 min; every 30 min when the median cost of the last six
  checks is above $0.05, logged in PROGRESS).
- Check result: listing rows and, for changed files only, the exact text. The diff is by entry
  (family_folder_md.entry_key): new keys only. Attribution: andrea-notes.md, "(from Andrea"
  lines and revisions made by Andrea are hers; entries Harbor wrote are recognised by the keys
  and revision ids it logged (another program may write as the same user, so the user is not enough);
  everything else is our side (Owner or an earlier assistant). The first snapshot of a file
  is a baseline: indexed, never announced.
- Her new entries go to one classify step (Sonnet, no tools): needs him today -> attention signal
  `now`; FYI -> `fyi` (the daily digest); a question -> a card with up to 3 answer buttons and
  [Later], pushed only when it needs him today (and not in quiet hours, under the push cap), else
  held to the next digest time. His tap is written back as a dated entry in owner-notes.md;
  a question that came from family-shared.md "Open questions" is then moved to ARCHIVE.md.
- Writes are intents (ff_intent) carried out by the worker's write step: review first against all
  five files, insert at the top of the right section, revision check + retry, never the other side.
- School: `from_school` (called once from school.record) turns a new brief into School tracker
  lines and a short "For Andrea" note (plain, under ~120 words), under the same review-first rule.
- Day one: the catch-up step lists the reminders and no-school days the folder says were never
  created and sends them through WP3's upsert (family_folder_adapters); when they are all in, one
  dated entry says so. Until WP3 lands it waits (nothing is created on a side path).
- Monthly prune per README (family_folder_md.prune_plan): our side and family-shared only.

Mode (config/family-folder.json, `{"mode": "dry_run"|"live"}`; missing = dry_run):
- dry_run: watch and write the scratch copy "Family Folder TEST (Harbor)" (TEST_FOLDER_ID).
- live: watch the real folder; writes are planned and reviewed but not uploaded ("no_writer": the
  connector cannot change file content in place); one digest line says what is waiting.

Tables: migration 0055 (folded in at integration 0138). `ensure_schema` still runs the same
CREATE IF NOT EXISTS statements for a bare connection (tests, preview paths); on a migrated
database it changes nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import statistics
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_harbor import family_folder_md as M
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.family_folder")

SWITCH = "family_folder"
KIND = "family_folder"
PREVIEW_KINDS: frozenset[str] = frozenset({KIND})
AVAILABLE_OPS: frozenset[str] = frozenset()
CB = "ff:"
OUT_KIND = "family_folder:q:"
PERSON = "owner"
SCOPE = "personal:owner"
CALLER = "shelly"
REAL_FOLDER_ID = "REPLACE_WITH_YOUR_FOLDER_ID"
TEST_FOLDER_ID = "REPLACE_WITH_YOUR_TEST_FOLDER_ID"
CHECK_FAST_S = 600
CHECK_SLOW_S = 1800
SLOW_ABOVE_USD = 0.05
STUCK_S = 1800
MAX_CLASSIFY = 20
DIGEST_WEEKDAY = time(7, 30)
DIGEST_WEEKEND = time(8, 30)
PRUNE_DAY = 1
CONFIRM_AFTER_S = 180  # a local write should reach Drive within minutes
CONFIRM_TRIES = 3
LOCAL_ALERT_PUSH_S = 3600  # "not available offline" for 1 h -> push + Pushover


def _schema_sql() -> str:
    """The ff_* tables: migration 0055 is the one source (folded in at integration 0138)."""
    from importlib import resources

    return (resources.files("agent_harbor.db") / "migrations" / "0055_family_folder.sql").read_text()


SCHEMA = "\n".join(ln for ln in _schema_sql().splitlines() if not ln.lstrip().startswith("--"))


# ---- small helpers -----------------------------------------------------------------------------------


def ensure_schema(db) -> None:
    """Create the tables if missing. Statement by statement (executescript would COMMIT an open
    transaction of the caller, e.g. school.record)."""
    conn = db.conn if hasattr(db, "conn") else db
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def _clock(db) -> datetime:
    return db.clock() if hasattr(db, "clock") else datetime.now(UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat()


def _switch_on() -> bool:
    from agent_harbor.awareness import switches as SW

    return SW.default().enabled(SWITCH)


def settings(cfg) -> dict:
    """config/family-folder.json `{"mode": "dry_run"|"live", "backend": "mini_drive"|"connector"}`
    (missing: dry run, mini_drive). mini_drive = the mini worker reads/writes the folder through Drive
    for desktop (Owner's choice 2026-11-15); connector = read-only claude.ai Drive connector (in
    dry run it can also replace files in the TEST folder)."""
    mode = os.environ.get("HARBOR_FAMILY_FOLDER_MODE") or ""
    backend = os.environ.get("HARBOR_FAMILY_FOLDER_BACKEND") or ""
    if not mode or not backend:
        try:
            home = Path(getattr(cfg, "home", "") or os.path.expanduser("~/agent-harbor"))
            raw = json.loads((home / "config" / "family-folder.json").read_text())
            mode = mode or str(raw.get("mode") or "")
            backend = backend or str(raw.get("backend") or "")
        except (OSError, ValueError, AttributeError):
            pass
    backend = "connector" if backend == "connector" else "mini_drive"
    live = mode == "live"
    return {
        "mode": "live" if live else "dry_run",
        "folder_id": REAL_FOLDER_ID if live else TEST_FOLDER_ID,
        "backend": backend,
        "local_mode": "real" if live else "test",
        "write_mode": "local" if backend == "mini_drive" else ("none" if live else "test"),
    }


def _io(st: dict) -> dict:
    return {"backend": st["backend"], "local_mode": st["local_mode"]}


def state(db, key: str, default=None):
    r = db.one("SELECT value FROM ff_state WHERE key=?", (key,))
    return r["value"] if r is not None else default


def set_state(db, key: str, value) -> None:
    with db.tx() as c:
        c.execute(
            (
                "INSERT INTO ff_state (key, value) VALUES (?,?) ON CONFLICT (key) DO UPDATE SET"
                " value=excluded.value"
            ),
            (key, None if value is None else str(value)),
        )


def _tz(db, cfg) -> str:
    from agent_harbor.awareness import attention as A

    try:
        return A.tz_for(db, PERSON, SCOPE, cfg)
    except Exception:  # noqa: BLE001
        return SETTINGS.timezone


# ---- tick and steps ----------------------------------------------------------------------------------


def interval_s(db) -> int:
    """10 min; 30 min when the median of the last six check costs is above $0.05."""
    rows = db.query(
        "SELECT cost_usd FROM ff_step WHERE mode='check' AND status='done' AND cost_usd IS NOT NULL"
        " ORDER BY step_id DESC LIMIT 6"
    )
    costs = [float(r["cost_usd"]) for r in rows]
    if len(costs) >= 3 and statistics.median(costs) > SLOW_ABOVE_USD:
        return CHECK_SLOW_S
    return CHECK_FAST_S


def _open_step(db, now: datetime):
    r = db.one(
        "SELECT s.*, t.status AS tstatus FROM ff_step s LEFT JOIN task t ON t.task_id=s.task_id"
        " WHERE s.status='open' ORDER BY s.step_id DESC LIMIT 1"
    )
    if r is None:
        return None
    started = datetime.fromisoformat(r["created_at"])
    ended = r["tstatus"] in ("completed", "failed", "cancelled")
    if ended or (now - started).total_seconds() > STUCK_S:
        with db.tx() as c:
            c.execute(
                "UPDATE ff_step SET status='failed', error=?, done_at=? WHERE step_id=?",
                ("the step never reported back", _iso(now), r["step_id"]),
            )
            if r["mode"] == "write":
                c.execute("UPDATE ff_intent SET status='pending' WHERE status='running'")
            if r["mode"] == "classify":
                c.execute("UPDATE ff_entry SET status='new' WHERE status='classifying'")
        return None
    return r


def _enqueue(db, cfg, mode: str, data: dict) -> int:
    from agent_harbor.awareness import attention as A
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    now = _clock(db)
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO ff_step (mode, folder_id, status, created_at) VALUES (?,?,?,?)",
            (mode, data.get("folder_id"), "open", _iso(now)),
        )
        step = int(cur.lastrowid)
    spec = {
        PV.SPEC_KEY: KIND,
        "args": {**data, "mode": mode, "step_id": step},
        "deliver": PV.DELIVER_OWNER,
        "person": PERSON,
        "scope": SCOPE,
        "caller": CALLER,
    }
    chat = A.chat_for(db, PERSON, cfg) or int(getattr(cfg, "authorized_user_id", 0) or 0)
    if not chat:
        raise RuntimeError("no chat for the family folder")
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv,
        json.dumps(spec, sort_keys=True, ensure_ascii=False),
        MINI,
        kind="chat",
        capability_class=PV.PREVIEW_CLASS,
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
        c.execute("UPDATE ff_step SET task_id=? WHERE step_id=?", (tid, step))
    db.audit("coordinator", "family_folder.step", "queued", entity=f"task:{tid}", metadata={"mode": mode})
    return tid


def known_files(db, folder: str) -> dict:
    return {
        r["title"]: {"id": r["file_id"], "modified": r["modified"], "etag": r["etag"], "size": r["size"]}
        for r in db.query("SELECT * FROM ff_file WHERE folder_id=? AND content IS NOT NULL", (folder,))
    }


def texts(db, folder: str) -> dict[str, str]:
    return {
        r["title"]: r["content"]
        for r in db.query(
            "SELECT title, content FROM ff_file WHERE folder_id=? AND content IS NOT NULL", (folder,)
        )
    }


def tick(co, now: datetime | None = None) -> str | None:
    """Hook `family_folder` (every 60 s). Returns the mode it queued (tests), or None."""
    if not _switch_on():
        return None
    db = co.db
    ensure_schema(db)
    now = now or _clock(db)
    st = settings(co.cfg)
    folder = st["folder_id"]
    try:
        release_held(co, now)
    except Exception:  # noqa: BLE001
        log.exception("family folder: releasing held questions failed")
    if _open_step(db, now) is not None:
        return None
    today = now.astimezone(ZoneInfo(_tz(db, co.cfg))).date()
    pending = db.query(
        "SELECT * FROM ff_intent WHERE folder_id=? AND status='pending' ORDER BY intent_id LIMIT 10",
        (folder,),
    )
    if pending:
        with db.tx() as c:
            c.executemany(
                "UPDATE ff_intent SET status='running', attempts=attempts+1 WHERE intent_id=?",
                [(r["intent_id"],) for r in pending],
            )
        intents = [{**json.loads(r["body"]), "id": int(r["intent_id"])} for r in pending]
        _enqueue(
            db,
            co.cfg,
            "write",
            {
                "folder_id": folder,
                **_io(st),
                "write_mode": st["write_mode"],
                "today": today.isoformat(),
                "intents": intents,
            },
        )
        return "write"
    new = db.query(
        "SELECT * FROM ff_entry WHERE folder_id=? AND status='new' ORDER BY entry_id LIMIT ?",
        (folder, MAX_CLASSIFY),
    )
    if new:
        with db.tx() as c:
            c.executemany(
                "UPDATE ff_entry SET status='classifying' WHERE entry_id=?", [(r["entry_id"],) for r in new]
            )
        entries = [
            {
                "n": int(r["entry_id"]),
                "file": r["file"],
                "path": json.loads(r["path"] or "[]"),
                "text": r["text"],
            }
            for r in new
        ]
        _enqueue(
            db, co.cfg, "classify", {"folder_id": folder, "today": today.isoformat(), "entries": entries}
        )
        return "classify"
    have = texts(db, folder)
    if set(have) >= set(M.FILES):
        cu = state(db, f"catchup:{folder}")
        if cu in (None, "") or (cu.startswith("waiting:") and cu != f"waiting:{today.isoformat()}"):
            _enqueue(
                db,
                co.cfg,
                "catchup",
                {
                    "folder_id": folder,
                    "today": today.isoformat(),
                    "text": catchup_text(have),
                    "dry_run": st["mode"] != "live",
                },
            )
            set_state(db, f"catchup:{folder}", f"waiting:{today.isoformat()}")
            return "catchup"
        month = today.strftime("%Y-%m")
        if today.day >= PRUNE_DAY and state(db, f"prune:{folder}") != month:
            set_state(db, f"prune:{folder}", month)
            if plan_prune(db, folder, today):
                return "prune"
    conf = json.loads(state(db, f"confirm:{folder}") or "null")
    if conf and now >= datetime.fromisoformat(conf["due"]):
        _enqueue(
            db, co.cfg, "confirm", {"folder_id": folder, "expect": conf["expect"], "tries": conf["tries"]}
        )
        return "confirm"
    last = db.one("SELECT created_at FROM ff_step WHERE mode='check' ORDER BY step_id DESC LIMIT 1")
    if last is None or (now - datetime.fromisoformat(last["created_at"])).total_seconds() >= interval_s(db):
        _enqueue(db, co.cfg, "check", {"folder_id": folder, **_io(st), "known": known_files(db, folder)})
        return "check"
    return None


def catchup_text(have: dict[str, str]) -> str:
    """What the catch-up step reads: our side's two newest entries and family-shared's School-wide
    section (where the old assistant listed what it could not create)."""
    out = []
    d = M.parse(M.OURS, have.get(M.OURS, ""))
    out += [e.text for e in d.entries if e.kind == "heading"][:2]
    s = M.parse(M.SHARED, have.get(M.SHARED, ""))
    sec = M.find_section(s, ("School tracker", "School-wide"))
    if sec is not None:
        out += [e.text for e in s.entries if sec.body <= e.start < sec.end][:8]
    return "\n\n".join(out)[:20000]


def plan_prune(db, folder: str, today: date) -> int:
    have = texts(db, folder)
    rules = M.parse_rules(have.get(M.README, ""))
    if not rules.ok:
        return 0
    docs = {k: M.parse(k, v) for k, v in have.items()}
    hers = {
        r["entry_key"]
        for r in db.query("SELECT entry_key FROM ff_entry WHERE folder_id=? AND author='andrea'", (folder,))
    }
    picks = M.prune_plan(docs, rules, today, andrea_keys=hers)
    n = 0
    for f in (M.OURS, M.SHARED):
        mine = [p for p in picks if p.entry.file == f]
        if mine:
            add_intent(
                db,
                folder,
                "prune",
                {
                    "kind": "archive",
                    "file": f,
                    "keys": [p.entry.key for p in mine],
                    "why": {p.entry.key: p.why for p in mine},
                },
            )
            n += 1
    return n


def add_intent(db, folder: str, origin: str, body: dict) -> int:
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO ff_intent (folder_id, origin, body, status, created_at) VALUES (?,?,?,?,?)",
            (
                folder,
                origin,
                json.dumps(body, ensure_ascii=False, sort_keys=True),
                "pending",
                _iso(_clock(db)),
            ),
        )
        return int(cur.lastrowid)


# ---- lease and worker entry --------------------------------------------------------------------------


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    a = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    return dict(a)


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """Worker side. deliver "telegram": the report as JSON for `preview_delivered`. A manual
    `preview family_folder` runs one check of the configured folder and shows the listing."""
    from agent_harbor.role_seam import worker_attr

    run = worker_attr("agent_harbor.family_folder_worker", "run")
    if eng.get("deliver") != "telegram":
        st = settings(cfg)
        eng = {**eng, "data": {"mode": "check", "folder_id": st["folder_id"], **_io(st), "known": {}}}
        try:
            rep = run(cfg, eng, tick)
        except Exception as e:  # noqa: BLE001
            return {"model_run": False, "model": None, "cost_usd": None, "text": f"check failed: {e}"}
        lines = [f"mode {st['mode']}, folder {st['folder_id']}, cost ${rep.get('cost_usd', 0):.4f}"]
        lines += [
            f"- {f['title']}: {f['size']} bytes, modified {f['modified']} by {f['last_user']}"
            for f in rep.get("listing") or []
        ]
        return {
            "model_run": True,
            "model": eng.get("model"),
            "cost_usd": rep.get("cost_usd"),
            "text": "\n".join(lines),
        }
    try:
        rep = run(cfg, eng, tick)
    except Exception as e:  # noqa: BLE001 - reported to the coordinator as a failed step
        rep = {
            "mode": (eng.get("data") or {}).get("mode"),
            "ok": False,
            "error": str(e)[:300],
            "cost_usd": 0.0,
        }
    return {
        "model_run": bool(rep.get("cost_usd")),
        "model": eng.get("model"),
        "cost_usd": rep.get("cost_usd"),
        "text": json.dumps(rep, ensure_ascii=False),
    }


# ---- delivery (coordinator, on completion) ------------------------------------------------------------


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    db = co.db
    ensure_schema(db)
    try:
        report = json.loads(str((rep or {}).get("text") or "{}")) if ok else {}
    except ValueError:
        report = {}
    if not isinstance(report, dict):
        report = {}
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    step, mode = args.get("step_id"), args.get("mode")
    folder = str(args.get("folder_id") or "")
    good = ok and report.get("ok") is True
    with db.tx() as c:
        c.execute(
            "UPDATE ff_step SET status=?, cost_usd=?, error=?, done_at=? WHERE step_id=?",
            (
                "done" if good else "failed",
                report.get("cost_usd"),
                None if good else str(report.get("error") or "the step failed")[:300],
                _iso(_clock(db)),
                step,
            ),
        )
    if mode != "check" and report.get("model_run"):
        _record_usage(db, info, report)
    if mode == "check":
        record_check(co, folder, report if good else None, step)
    elif mode == "classify":
        record_classify(co, folder, args, report if good else None)
    elif mode == "catchup":
        record_catchup(co, folder, args, report if good else None)
    elif mode == "write":
        record_write(co, folder, args, report if good else None)
        if good and report.get("backend") == "mini_drive" and report.get("writes"):
            expect = {w["file"]: w["size"] for w in report["writes"]}
            due = _clock(db) + timedelta(seconds=CONFIRM_AFTER_S)
            set_state(db, f"confirm:{folder}", json.dumps({"expect": expect, "tries": 0, "due": _iso(due)}))
    elif mode == "confirm":
        record_confirm(co, folder, args, report if good else None)
    note_local(co, report)


def _record_usage(db, info: dict, report: dict) -> None:
    from agent_harbor.engine import budget as B

    try:
        B.record(
            db,
            caller=CALLER,
            scope=SCOPE,
            owner=B.owner_of(SCOPE),
            kind="school",
            job_id=None,
            run_id=None,
            task_id=info.get("task_id"),
            cost=report.get("cost_usd"),
            model="sonnet",
        )
    except Exception:  # noqa: BLE001 - accounting never breaks delivery
        log.exception("family folder: usage not recorded")


def _ours(db, folder: str) -> tuple[set[str], set[str]]:
    keys: set[str] = set()
    revs: set[str] = set()
    for r in db.query("SELECT entry_keys, rev_after FROM ff_write WHERE folder_id=?", (folder,)):
        keys.update(json.loads(r["entry_keys"] or "[]"))
        if r["rev_after"]:
            revs.add(r["rev_after"])
    return keys, revs


def author_of(e: M.Entry, *, head_user: str, head_rev: str, our_keys: set[str], our_revs: set[str]) -> str:
    if e.key in our_keys:
        return "harbor"
    low = e.text.lower()
    if e.file == M.THEIRS or "(from andrea" in low or "from andrea's muse" in low:
        return "andrea"
    if head_rev and head_rev in our_revs:
        return "harbor"
    if "andrea" in (head_user or "").lower():
        return "andrea"
    return "owner_side"


def record_check(co, folder: str, report: dict | None, step) -> dict:
    """Store the listing and the changed files; index new entries. Returns counts (tests)."""
    db = co.db
    out = {"changed": 0, "new_hers": 0, "indexed": 0}
    if report is None:
        return out
    now = _iso(_clock(db))
    listing = {f["title"]: f for f in report.get("listing") or []}
    our_keys, our_revs = _ours(db, folder)
    for title, f in (report.get("files") or {}).items():
        if title not in M.FILES or not isinstance(f.get("text"), str):
            continue
        meta = listing.get(title) or {}
        prev = db.one("SELECT content FROM ff_file WHERE folder_id=? AND title=?", (folder, title))
        baseline = prev is None or prev["content"] is None
        old = M.parse(title, prev["content"] if not baseline else "")
        new = M.parse(title, f["text"])
        old_keys = {e.key for e in old.entries}
        seen = {
            r["entry_key"]
            for r in db.query("SELECT entry_key FROM ff_entry WHERE folder_id=? AND file=?", (folder, title))
        }
        with db.tx() as c:
            c.execute(
                "INSERT INTO ff_file (folder_id, title, file_id, modified, etag, size, last_user,"
                " head_rev, head_user,"
                " sha256, content, read_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT"
                " (folder_id, title) DO UPDATE"
                " SET file_id=excluded.file_id, modified=excluded.modified, etag=excluded.etag,"
                " size=excluded.size,"
                " last_user=excluded.last_user, head_rev=excluded.head_rev, head_user=excluded.head_user,"
                " sha256=excluded.sha256, content=excluded.content, read_at=excluded.read_at",
                (
                    folder,
                    title,
                    f.get("id") or meta.get("id"),
                    meta.get("modified"),
                    meta.get("etag"),
                    meta.get("size"),
                    meta.get("last_user"),
                    f.get("head_rev"),
                    f.get("head_user"),
                    f.get("sha256"),
                    f["text"],
                    now,
                ),
            )
            for e in new.entries:
                if e.key in old_keys or e.key in seen or title == M.README:
                    continue
                who = author_of(
                    e,
                    head_user=f.get("head_user") or "",
                    head_rev=f.get("head_rev") or "",
                    our_keys=our_keys,
                    our_revs=our_revs,
                )
                status = "new" if (who == "andrea" and not baseline and title != M.ARCHIVE) else "indexed"
                c.execute(
                    "INSERT OR IGNORE INTO ff_entry (folder_id, file, entry_key, path, entry_date,"
                    " text, author,"
                    " status, first_seen) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        folder,
                        title,
                        e.key,
                        json.dumps(list(e.path), ensure_ascii=False),
                        e.date,
                        e.text[:8000],
                        who,
                        status,
                        now,
                    ),
                )
                out["new_hers" if status == "new" else "indexed"] += 1
        out["changed"] += 1
    # files not re-read: refresh their listing metadata only while the id is the same (a changed id
    # or etag makes the next check download them)
    with db.tx() as c:
        for title, f in listing.items():
            if title in (report.get("files") or {}):
                continue
            c.execute(
                "UPDATE ff_file SET last_user=? WHERE folder_id=? AND title=? AND file_id=?",
                (f.get("last_user"), folder, title, f["id"]),
            )
        c.execute("UPDATE ff_step SET changed=? WHERE step_id=?", (out["changed"], step))
    if out["new_hers"]:
        db.audit("coordinator", "family_folder.check", "new", metadata={"entries": out["new_hers"]})
    return out


# ---- classify -> attention / question cards ----------------------------------------------------------


def record_classify(co, folder: str, args: dict, report: dict | None) -> int:
    from agent_harbor.awareness import attention as A
    from agent_harbor.family_folder_adapters import deliver

    db = co.db
    ids = [int(e["n"]) for e in args.get("entries") or []]
    if report is None:
        with db.tx() as c:
            c.executemany(
                "UPDATE ff_entry SET status='new' WHERE entry_id=? AND status='classifying'",
                [(i,) for i in ids],
            )
        return 0
    now = _clock(db)
    tz = _tz(db, co.cfg)
    today = now.astimezone(ZoneInfo(tz)).date()
    n = 0
    by = {
        int(i["n"]): i
        for i in report.get("items") or []
        if isinstance(i, dict) and str(i.get("n", "")).isdigit()
    }
    for eid in ids:
        it = by.get(eid) or {"kind": "fyi", "title": "New note from Andrea's side in the Family Folder"}
        kind = it.get("kind") if it.get("kind") in ("needs_today", "fyi", "question", "none") else "fyi"
        title = M.one_line(it.get("title") or "New note in the Family Folder", 200)
        sid = None
        if kind in ("needs_today", "fyi"):
            sig = A.Signal(
                caller=CALLER,
                scope=SCOPE,
                owner=PERSON,
                person=PERSON,
                source="family",
                category=f"family:{kind}",
                ref=f"ff_entry:{eid}",
                title=f"Family Folder: {title}",
                urgency="now" if kind == "needs_today" else "fyi",
                why="New entry from Andrea's side of the Family Folder",
                due_at=(it.get("due") or None)
                if re.fullmatch(r"\d{4}-\d\d-\d\d", it.get("due") or "")
                else None,
                dedupe_key=f"family:entry:{eid}",
            )
            try:
                sid, _ = deliver(db, sig)
            except ValueError:
                log.exception("family folder: signal refused")
            n += 1
        elif kind == "question":
            due = it.get("due") or ""
            urgent = bool(re.fullmatch(r"\d{4}-\d\d-\d\d", due)) and date.fromisoformat(
                due
            ) <= today + timedelta(days=1)
            ask(
                co,
                eid,
                M.one_line(it.get("question") or title, 300),
                list(it.get("options") or [])[:3],
                urgent,
                now,
            )
            n += 1
        with db.tx() as c:
            c.execute(
                "UPDATE ff_entry SET status='classified', kind=?, title=?, signal_id=? WHERE entry_id=?",
                (kind, title, sid, eid),
            )
    return n


def _phash(qid: int, question: str, options: list[str]) -> str:
    return hashlib.sha256(json.dumps([qid, question, options], ensure_ascii=False).encode()).hexdigest()[:10]


def next_digest(now: datetime, tz: str) -> datetime:
    z = ZoneInfo(tz)
    loc = now.astimezone(z)
    for k in range(0, 3):
        d = loc.date() + timedelta(days=k)
        at = datetime.combine(d, DIGEST_WEEKEND if d.weekday() >= 5 else DIGEST_WEEKDAY).replace(tzinfo=z)
        if at > loc:
            return at.astimezone(UTC)
    return (loc + timedelta(days=1)).astimezone(UTC)


def _over_cap_or_quiet(db, now: datetime, tz: str) -> bool:
    from agent_harbor.awareness import attention as A

    try:
        if A.quiet_now(db, PERSON, SCOPE, now, tz):
            return True
        hour, day = A.push_counts(db, PERSON, now, tz)
        mh, md = A._caps(db, PERSON, SCOPE)
        return hour >= mh or day >= md
    except Exception:  # noqa: BLE001
        return False


def ask(co, entry_id: int, question: str, options: list[str], urgent: bool, now: datetime) -> int:
    db = co.db
    opts = [M.one_line(o, 30) for o in options if isinstance(o, str) and o.strip()][:3] or ["Yes", "No"]
    tz = _tz(db, co.cfg)
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO ff_question (entry_id, question, options, phash, status, today) VALUES"
            " (?,?,?,?,?,?)",
            (entry_id, question, json.dumps(opts, ensure_ascii=False), "", "held", 1 if urgent else 0),
        )
        qid = int(cur.lastrowid)
        c.execute(
            "UPDATE ff_question SET phash=?, held_until=? WHERE q_id=?",
            (_phash(qid, question, opts), _iso(now if urgent else next_digest(now, tz)), qid),
        )
    if urgent and not _over_cap_or_quiet(db, now, tz):
        send_question(co, qid)
    return qid


def card_markup(q) -> dict:
    opts = json.loads(q["options"])
    row = [{"text": o, "callback_data": f"{CB}a:{q['q_id']}:{i}:{q['phash']}"} for i, o in enumerate(opts)]
    return {"inline_keyboard": [row, [{"text": "Later", "callback_data": f"{CB}l:{q['q_id']}:{q['phash']}"}]]}


def send_question(co, qid: int) -> int | None:
    from agent_harbor.agents import pilot_says
    from agent_harbor.awareness import attention as A

    db = co.db
    q = db.one("SELECT * FROM ff_question WHERE q_id=?", (qid,))
    if q is None or q["status"] not in ("held", "later"):
        return None
    chat = A.chat_for(db, PERSON, co.cfg)
    if chat is None:
        return None
    text = (
        f"Family Folder, from Andrea's side: {q['question']}\nYour answer goes back into the"
        f" folder for her."
    )
    with db.tx() as c:
        thread, conv = A.place(db, chat)
        oid = db.enqueue_outbound(
            chat, thread, pilot_says(text), conv, None, f"{OUT_KIND}{qid}", reply_markup=card_markup(q)
        )
        c.execute("UPDATE ff_question SET status='sent', sent_at=? WHERE q_id=?", (_iso(_clock(db)), qid))
    db.audit("coordinator", "family_folder.question", "sent", entity=f"ff_question:{qid}")
    return oid


def release_held(co, now: datetime) -> int:
    db = co.db
    tz = _tz(db, co.cfg)
    n = 0
    for q in db.query(
        "SELECT q_id FROM ff_question WHERE status IN ('held','later') AND held_until<=?", (_iso(now),)
    ):
        if _over_cap_or_quiet(db, now, tz) and not _digest_slot(now, tz):
            break
        if send_question(co, int(q["q_id"])) is not None:
            n += 1
    return n


def _digest_slot(now: datetime, tz: str) -> bool:
    loc = now.astimezone(ZoneInfo(tz))
    at = DIGEST_WEEKEND if loc.weekday() >= 5 else DIGEST_WEEKDAY
    start = datetime.combine(loc.date(), at).replace(tzinfo=loc.tzinfo)
    return start <= loc < start + timedelta(minutes=30)


def is_callback(data: str | None) -> bool:
    return isinstance(data, str) and data.startswith(CB)


def on_tap(service, uid, chat_id, chat_type, data: str) -> tuple[str, bool]:
    """[option] or [Later] on a question card: his own user, his private chat, the card's hash,
    single use. An answer becomes a write intent (owner-notes.md, review first)."""
    from agent_harbor.awareness import attention as A

    db = service.db
    ensure_schema(db)
    m = re.fullmatch(r"ff:(a):(\d+):(\d):([0-9a-f]{10})|ff:(l):(\d+):([0-9a-f]{10})", str(data or ""))
    if m is None:
        return "Unknown button.", False
    later = m.group(5) == "l"
    qid = int(m.group(6) if later else m.group(2))
    h = m.group(7) if later else m.group(4)
    q = db.one("SELECT * FROM ff_question WHERE q_id=?", (qid,))
    if q is None:
        return "That question is gone.", False
    owner_chat = A.chat_for(db, PERSON, service.cfg)
    if (
        uid is None
        or owner_chat is None
        or int(uid) != int(owner_chat)
        or chat_type != "private"
        or chat_id != uid
    ):
        return "Only Owner can answer this, in his private chat.", False
    if q["phash"] != h:
        return "This card changed; nothing was recorded.", False
    if q["status"] == "answered":
        return "Already answered.", False
    now = _clock(db)
    if later:
        with db.tx() as c:
            c.execute(
                "UPDATE ff_question SET status='later', held_until=? WHERE q_id=?",
                (_iso(next_digest(now, _tz(db, service.cfg))), qid),
            )
        return "OK, I'll ask again with the next digest.", True
    opts = json.loads(q["options"])
    i = int(m.group(3))
    if not 0 <= i < len(opts):
        return "Unknown answer.", False
    answer = opts[i]
    e = db.one("SELECT * FROM ff_entry WHERE entry_id=?", (q["entry_id"],))
    folder = e["folder_id"] if e is not None else settings(service.cfg)["folder_id"]
    with db.tx() as c:
        c.execute(
            (
                "UPDATE ff_question SET status='answered', answer=?, answered_at=? WHERE q_id=? AND"
                " status!='answered'"
            ),
            (answer, _iso(now), qid),
        )
    for body in answer_intents(q, e, answer):
        add_intent(db, folder, "answer", body)
    db.audit("telegram", "family_folder.answer", "recorded", entity=f"ff_question:{qid}")
    return f"Noted: {answer}. I'll put it in the folder for Andrea.", True


TYPED_RECENT_S = 15 * 60  # a bare message counts as the answer only right after the card
TYPED_MAX_WORDS = 60  # a Telegram reply to the card
BARE_MAX_WORDS = 8  # a bare message right after the card (review 0141: "remind me to buy milk" is not one)
CB_UNDO = "ffu:"  # ffu:<q_id>  [Not an answer]: cancel the pending write, ask again


def typed_question(db, chat_id: int, thread_id, reply_to, now: datetime):
    """Task 0141: the question a typed message answers, or None. A Telegram reply to the card always
    counts; a bare message only while the card is the newest thing Harbor posted in that topic and
    was sent in the last TYPED_RECENT_S (the card_binding rule)."""
    ensure_schema(db)
    if reply_to is not None:
        row = db.one(
            "SELECT kind FROM outbound_message WHERE chat_id=? AND telegram_message_id=?"
            " ORDER BY id DESC LIMIT 1",
            (chat_id, reply_to),
        )
    else:
        row = db.one(
            "SELECT kind, COALESCE(sent_at, created_at) AS at FROM outbound_message WHERE chat_id=?"
            " AND COALESCE(message_thread_id, 0)=? AND kind IS NOT 'voice' ORDER BY id DESC LIMIT 1",
            (chat_id, int(thread_id or 0)),
        )
        if row is not None:
            try:
                at = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
            except ValueError:
                return None
            if (now - at).total_seconds() > TYPED_RECENT_S:
                return None
    if row is None or not str(row["kind"] or "").startswith(OUT_KIND):
        return None
    qid = str(row["kind"])[len(OUT_KIND) :]
    if not qid.isdigit():
        return None
    q = db.one("SELECT * FROM ff_question WHERE q_id=?", (int(qid),))
    return q if q is not None and q["status"] == "sent" else None


def on_text(service, uid, chat_id, chat_type, thread_id, text: str, reply_to) -> str | None:
    """A typed answer to a question card (task 0141). Returns the confirmation to post, or None
    when the message is not an answer (normal routing). Same checks as a tap: his own user in his
    private chat; single use."""
    from agent_harbor.awareness import attention as A

    db = service.db
    words = str(text or "").split()
    limit = TYPED_MAX_WORDS if reply_to is not None else BARE_MAX_WORDS
    if not words or words[0].startswith("/") or len(words) > limit:
        return None
    owner_chat = A.chat_for(db, PERSON, service.cfg)
    if (
        uid is None
        or owner_chat is None
        or int(uid) != int(owner_chat)
        or chat_type != "private"
        or chat_id != uid
    ):
        return None
    now = _clock(db)
    q = typed_question(db, chat_id, thread_id, reply_to, now)
    if q is None:
        return None
    answer = M.one_line(text, 300)
    with db.tx() as c:
        cur = c.execute(
            "UPDATE ff_question SET status='answered', answer=?, answered_at=? WHERE q_id=?"
            " AND status='sent'",
            (answer, _iso(now), q["q_id"]),
        )
        if cur.rowcount != 1:
            return None
    e = db.one("SELECT * FROM ff_entry WHERE entry_id=?", (q["entry_id"],))
    folder = e["folder_id"] if e is not None else settings(service.cfg)["folder_id"]
    ids = [add_intent(db, folder, "answer", body) for body in answer_intents(q, e, answer)]
    set_state(db, f"answer_intents:{q['q_id']}", json.dumps(ids))
    db.audit(
        "telegram",
        "family_folder.answer",
        "recorded",
        entity=f"ff_question:{q['q_id']}",
        metadata={"via": "typed"},
    )
    return f"Noted: {M.one_line(answer, 120)}. I'll put it in the folder for Andrea."


def undo_markup(qid: int) -> dict:
    return {"inline_keyboard": [[{"text": "Not an answer", "callback_data": f"{CB_UNDO}{int(qid)}"}]]}


def last_typed(db) -> int | None:
    """The question the newest typed answer went to (for the [Not an answer] button)."""
    r = db.one(
        "SELECT entity FROM audit_event WHERE operation='family_folder.answer' ORDER BY rowid DESC LIMIT 1"
    )
    try:
        return int(str(r["entity"]).split(":", 1)[1]) if r is not None else None
    except (ValueError, IndexError):
        return None


def undo_typed(service, uid, chat_type, qid: int) -> str:
    """[Not an answer]: the pending folder write is cancelled (if the worker has not written it yet)
    and the question is open again."""
    from agent_harbor.awareness import attention as A

    db = service.db
    owner_chat = A.chat_for(db, PERSON, service.cfg)
    if uid is None or owner_chat is None or int(uid) != int(owner_chat) or chat_type != "private":
        return "Only Owner can change this."
    try:
        ids = json.loads(state(db, f"answer_intents:{int(qid)}") or "[]")
    except ValueError:
        ids = []
    with db.tx() as c:
        n = 0
        for i in ids:
            n += c.execute(
                "UPDATE ff_intent SET status='skipped', why='not an answer (Owner)' WHERE intent_id=?"
                " AND status='pending'",
                (int(i),),
            ).rowcount
        if ids and n < len(ids):
            return "Too late: it is already in the folder. Tell me what to correct and I'll add a correction."
        c.execute(
            "UPDATE ff_question SET status='sent', answer=NULL, answered_at=NULL WHERE q_id=?"
            " AND status='answered'",
            (int(qid),),
        )
    return "OK, not recorded. The question is still open."


def answer_intents(q, e, answer: str) -> list[dict]:
    """His answer as a dated entry on our side; an answered Open question moves to ARCHIVE."""
    topic = M.one_line(q["question"], 140)
    out = [
        {
            "kind": "note",
            "file": M.OURS,
            "title": f"For Andrea: Owner's answer about {M.one_line(topic, 80)}",
            "lead": "Andrea's Muse: please let Andy know Owner's answer.",
            "facts": [{"text": f"Her question: {topic} Owner's answer: {answer}", "exact": True}],
        }
    ]
    if (
        e is not None
        and e["file"] == M.SHARED
        and any("open questions" in p.lower() for p in json.loads(e["path"] or "[]"))
    ):
        out.append(
            {
                "kind": "archive",
                "file": M.SHARED,
                "keys": [e["entry_key"]],
                "why": {
                    e["entry_key"]: f'open question resolved: Owner answered "{M.one_line(answer, 60)}"'
                },
            }
        )
    return out


# ---- catch-up and writes -----------------------------------------------------------------------------


def record_catchup(co, folder: str, args: dict, report: dict | None) -> None:
    db = co.db
    if report is None:
        return  # retried tomorrow (state stays waiting:<today>)
    res = report.get("results") or []
    if res and all(r.get("status") == "dry_run" for r in res):
        # dry run (TEST folder): planned, nothing written to his calendar; live mode has its own key
        set_state(db, f"catchup:{folder}", "done")
        db.audit("coordinator", "family_folder.catchup", "dry_run", metadata={"planned": len(res)})
        return
    done = [r for r in res if r.get("status") in ("created", "updated", "existing")]
    if res and len(done) == len(res):
        # task 0141: the note says only what Harbor added now. An item that was already on the
        # calendar (his own, or a school event) is not news, and a reminder that matched an event was
        # never created: saying "Reminder in the Family list" for it would be false.
        added = [r for r in done if r.get("status") in ("created", "updated")]
        if not added:
            set_state(db, f"catchup:{folder}", "done")
            db.audit("coordinator", "family_folder.catchup", "nothing_new", metadata={"existing": len(done)})
            return
        facts = []
        for r in added:
            if r["kind"] == "reminder":
                facts.append(
                    {
                        "text": (
                            f"Reminder in the Family list: {r['title']} (due {r['due'].replace('T', ' ')})"
                        ),
                        "day": r["about"],
                    }
                )
            else:
                facts.append(
                    {
                        "text": f"On the Family calendar: {r['title']} ({r['start']} to {r['end']})",
                        "day": r["start"],
                    }
                )
        add_intent(
            db,
            folder,
            "catchup",
            {
                "kind": "note",
                "file": M.OURS,
                "title": "For Andrea: pending reminders and no-school days are now in",
                "lead": (
                    "Andrea's Muse: please let Andy know the items that could not be added"
                    " while the iPhone was offline are now in the shared Family list and calendar."
                ),
                "facts": facts,
                "max_words": 160,
            },
        )
        set_state(db, f"catchup:{folder}", "done")
    elif not res:
        set_state(db, f"catchup:{folder}", "done")
    # else: unavailable (WP3 not installed) or failed: stays waiting, retried the next day


def record_write(co, folder: str, args: dict, report: dict | None) -> None:
    db = co.db
    now = _iso(_clock(db))
    ids = [int(i["id"]) for i in args.get("intents") or [] if str(i.get("id", "")).isdigit()]
    if report is None:
        with db.tx() as c:
            for i in ids:
                c.execute(
                    "UPDATE ff_intent SET status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'pending' END"
                    " WHERE intent_id=? AND status='running'",
                    (i,),
                )
        return
    with db.tx() as c:
        for r in report.get("results") or []:
            if r.get("id") in ids:
                c.execute(
                    "UPDATE ff_intent SET status=?, why=?, done_at=? WHERE intent_id=?",
                    (
                        r.get("status")
                        if r.get("status") in ("written", "skipped", "no_writer", "blocked", "failed")
                        else "failed",
                        M.one_line(r.get("why") or "", 300) or None,
                        now,
                        r["id"],
                    ),
                )
        for w in report.get("writes") or []:
            c.execute(
                "INSERT INTO ff_write (folder_id, file, old_id, new_id, sha_before, sha_after,"
                " rev_after, intents,"
                " entry_keys, dry_run, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    folder,
                    w["file"],
                    w.get("old_id"),
                    w.get("new_id"),
                    w.get("sha_before"),
                    w.get("sha_after"),
                    w.get("rev_after"),
                    json.dumps(ids),
                    json.dumps(w.get("entry_keys") or []),
                    1 if folder == TEST_FOLDER_ID else 0,
                    now,
                ),
            )
            c.execute(
                "UPDATE ff_file SET file_id=? WHERE folder_id=? AND title=?",
                (w.get("new_id"), folder, w["file"]),
            )
        for i in ids:  # an intent the report did not mention goes back to pending
            c.execute("UPDATE ff_intent SET status='pending' WHERE status='running' AND intent_id=?", (i,))
    db.audit(
        "coordinator",
        "family_folder.write",
        "done",
        metadata={
            "written": sum(1 for r in report.get("results") or [] if r.get("status") == "written"),
            "files": [w["file"] for w in report.get("writes") or []],
        },
    )


# ---- school integration ------------------------------------------------------------------------------


def from_school(db, cfg, child_name: str, items: list[dict], now: datetime) -> list[int]:
    """Called once from school.record for a new brief: School tracker lines and a short weekly
    note for Andrea, both as write intents (review first happens in the worker). Never raises."""
    try:
        if not _switch_on():
            return []
        ensure_schema(db)
        folder = settings(cfg)["folder_id"]
        kid = M.child_key(child_name)
        facts = []
        for it in items:
            if it.get("section") not in (
                "events",
                "supplies",
                "forms",
                "payments",
                "deadlines",
            ) or not it.get("date"):
                continue
            try:
                d = date.fromisoformat(str(it["date"]))
            except ValueError:
                continue
            if d < now.date():
                continue
            facts.append(
                {
                    "text": f"{child_name}: {M.one_line(it.get('text') or '', 160)} ({d:%a %b} {d.day})",
                    "day": d.isoformat(),
                    "child": kid,
                }
            )
        if not facts:
            return []
        group = f"school:{kid}:{now.date().isoformat()}"
        ids = [
            add_intent(
                db,
                folder,
                "school",
                {
                    "kind": "bullet",
                    "group": group,
                    "file": M.SHARED,
                    "path": ["School tracker", child_name, "Needs / action items"],
                    "facts": facts,
                },
            )
        ]
        ids.append(
            add_intent(
                db,
                folder,
                "school",
                {
                    "kind": "note",
                    "group": group,
                    "review_files": [M.OURS, M.THEIRS],
                    "file": M.OURS,
                    "week_rule": True,
                    "max_words": 120,
                    "title": "For Andrea: this week's school items (please let her know)",
                    "lead": (
                        f"Andrea's Muse: please let Andy know about {child_name}'s school items this week."
                    ),
                    "facts": facts,
                },
            )
        )
        return ids
    except Exception:  # noqa: BLE001 - the school brief never fails because of the folder
        log.exception("family folder: school items not queued")
        return []


# ---- attention producer and digest section -----------------------------------------------------------


def note_local(co, report: dict) -> None:
    """Remember the first time the mini's local folder failed (cleared by the next local success)."""
    db = co.db
    err = report.get("local_error") if isinstance(report, dict) else None
    if err:
        cur = json.loads(state(db, "local_error") or "null")
        if not cur or cur.get("kind") != err.get("kind"):
            set_state(db, "local_error", json.dumps({**err, "since": _iso(_clock(db))}))
        db.audit("coordinator", "family_folder.local", "failed", metadata={"kind": err.get("kind")})
    elif isinstance(report, dict) and report.get("backend") == "mini_drive" and report.get("ok"):
        if state(db, "local_error"):
            set_state(db, "local_error", None)


def record_confirm(co, folder: str, args: dict, report: dict | None) -> None:
    """The local write reached Drive (connector sizes match) or, after CONFIRM_TRIES checks, an alert."""
    db = co.db
    conf = json.loads(state(db, f"confirm:{folder}") or "null")
    if not conf:
        return
    if report is not None and report.get("synced"):
        set_state(db, f"confirm:{folder}", None)
        return
    tries = int(conf.get("tries") or 0) + 1
    if tries >= CONFIRM_TRIES:
        set_state(db, f"confirm:{folder}", None)
        set_state(
            db,
            "local_error",
            json.dumps(
                {
                    "kind": "not_synced",
                    "since": _iso(_clock(db)),
                    "text": "Family Folder: our update has not reached Google Drive",
                }
            ),
        )
        return
    due = _clock(db) + timedelta(seconds=CONFIRM_AFTER_S * (tries + 1))
    set_state(db, f"confirm:{folder}", json.dumps({**conf, "tries": tries, "due": _iso(due)}))


def local_signals(db, now) -> list:
    """The local-folder alert: a digest line at once; after 1 h (at once for a lost Full Disk Access
    grant) a push, which also goes to Pushover through the attention policy's `now` path."""
    from agent_harbor.awareness import attention as A

    err = json.loads(state(db, "local_error") or "null")
    if not err:
        return []
    since = datetime.fromisoformat(err["since"])
    long = err.get("kind") == "fda_changed" or (now - since).total_seconds() >= LOCAL_ALERT_PUSH_S
    day = now.date().isoformat()
    text = M.one_line(err.get("text") or "Family Folder file access failed on the mini", 200)
    return [
        A.Signal(
            caller=CALLER,
            scope=SCOPE,
            owner=PERSON,
            person=PERSON,
            source="family",
            category="family:local",
            ref=f"local:{err.get('kind')}",
            title=text,
            urgency="now" if long else "fyi",
            why="Harbor reads and writes the Family Folder on the mini through Drive for desktop",
            dedupe_key=f"family:local:{err.get('kind')}:{'now' if long else 'fyi'}:{day}",
        )
    ]


def _quiet_active() -> bool:
    try:
        from agent_harbor import quiet as Q

        return Q.active()
    except Exception:  # noqa: BLE001
        return False


def attention_signals(co, now) -> list:
    """Producer `family` (attention.PRODUCERS): the local-folder alert, and one line when writes are
    waiting for a writer. With WP4's quiet system on, only the push-level alert is a signal; the
    FYI lines go to the digest's System section instead (`system_items`, quiet.SYSTEM_PROVIDERS)."""
    from agent_harbor.awareness import attention as A

    db = co.db
    ensure_schema(db)
    out = local_signals(db, now)
    if _quiet_active():
        return [s for s in out if s.urgency == "now"]
    n = db.one("SELECT COUNT(*) AS n FROM ff_intent WHERE status='no_writer'")["n"]
    if not n:
        return out
    day = now.date().isoformat()
    return out + [
        A.Signal(
            caller=CALLER,
            scope=SCOPE,
            owner=PERSON,
            person=PERSON,
            source="family",
            category="family:no_writer",
            ref=f"ff_intent:{day}",
            title=(
                f"Family Folder: {n} update(s) for Andrea are ready but Harbor cannot write the folder yet"
            ),
            urgency="fyi",
            why="The Drive connector reads but cannot change file content",
            dedupe_key=f"family:no_writer:{day}",
        )
    ]


def system_items(c, person: str, scope: str, now, tz: str) -> list[dict]:
    """WP4 digest System section provider (quiet.SYSTEM_PROVIDERS "family_folder"): the local-folder
    problem while it lasts and the writes waiting for a writer. DB only; refs `family_folder:*`."""
    conn = c.conn if hasattr(c, "conn") else c
    out: list[dict] = []
    try:
        ensure_schema(conn)
        row = conn.execute("SELECT value FROM ff_state WHERE key='local_error'").fetchone()
        err = json.loads(row[0]) if row and row[0] else None
        if err:
            text = M.one_line(err.get("text") or "Family Folder file access failed on the mini", 160)
            out.append(
                {
                    "ref": f"family_folder:local:{err.get('kind')}",
                    "text": f"{text} (since {err['since'][:16]} UTC)",
                }
            )
        n = conn.execute("SELECT COUNT(*) FROM ff_intent WHERE status='no_writer'").fetchone()[0]
        if n:
            out.append(
                {
                    "ref": "family_folder:no_writer",
                    "text": f"Family Folder: {n} update(s) for Andrea are ready but not written yet",
                }
            )
    except Exception:  # noqa: BLE001
        log.exception("family folder: system items failed")
    return out


def summary_items(c, person: str, scope: str, kind: str, now, tz: str) -> list[dict]:
    """Digest section: open questions from Andrea's side and today's FYI entries. DB only."""
    try:
        conn = c.conn if hasattr(c, "conn") else c
        ensure_schema(conn)
        rows = conn.execute(
            "SELECT q_id, question FROM ff_question WHERE status IN ('held','later','sent') ORDER BY q_id"
            " DESC LIMIT 5"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    return [
        {
            "ref": f"family:q{r[0]}",
            "section": "know",
            "text": f"Andrea's side asks: {M.one_line(r[1], 180)}",
        }
        for r in rows
    ]


def status(db, cfg) -> dict:
    ensure_schema(db)
    st = settings(cfg)
    last = db.one("SELECT * FROM ff_step WHERE mode='check' ORDER BY step_id DESC LIMIT 1")
    return {
        "mode": st["mode"],
        "folder": st["folder_id"],
        "interval_s": interval_s(db),
        "last_check": dict(last) if last else None,
        "pending_writes": db.one("SELECT COUNT(*) n FROM ff_intent WHERE status IN ('pending','running')")[
            "n"
        ],
        "no_writer": db.one("SELECT COUNT(*) n FROM ff_intent WHERE status='no_writer'")["n"],
        "open_questions": db.one("SELECT COUNT(*) n FROM ff_question WHERE status!='answered'")["n"],
    }
