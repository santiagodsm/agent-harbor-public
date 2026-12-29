"""Duplicates Harbor already put in the calendar and reminders (task 0132 WP3 3.6b), coordinator side,
DB only (no harbor-mac here; the worker removes the extras).

The same thing can reach the calendar twice: a newsletter in two languages, the same text twice, a
moved appointment. The upsert (mac_upsert) stops new ones; this module
lists the existing ones for the owner with one [Merge] button per set.

- `sync_items(db)`: mac_item rows from engine_action (calendar_event / reminder, done, with an
  external id) and school_calendar_event (added); stable key matter/<n>, item/<origin>, school/<key>.
- `scan(db, scope, today)`: duplicate sets among Harbor's own items (owner harbor, active): events on
  the same day with similar titles (mac_upsert.similar, loose: the owner confirms with [Merge]), or
  with word-for-word titles within 3 days (a moved appointment the strict upsert kept as two, 0139);
  reminders of one topic due from 3 days ago on. Never an item the owner created (none is in the DB
  as Harbor's). Keeps the newest with most detail (timed over all-day, longer title, newest).
- `digest_section(db, scope)`: (title, lines, reply_markup) for the daily digest (WP4 calls it).
- `merge(co, dup_id, actor)`: one worker task (engine_task mode 'undo', no action id, spec
  {"engine": "undo", "merge": <dup_id>}) that removes the extras: `cal delete --url <its harbor URL>
  --id <id>` / `rem complete --id <id>`; harbor-mac refuses anything without Harbor's URL.
- `record_merge(...)`: the worker's report -> mac_duplicate state, mac_item state, one line.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta

from agent_harbor import mac_upsert as U

log = logging.getLogger("agent_harbor.calendar_dedup")

CB_MERGE = "dupm:"  # dupm:<dup_id>
REMINDER_BACK_DAYS = 3  # older ones are mostly completed by him (the DB cannot tell)
MAX_SETS = 6
OUT_KIND = "calendar_dedup"


# ---- sync: the records ----------------------------------------------------------------------------


def _key_of_action(a) -> str:
    if a["matter_id"] is not None:
        return f"matter/{a['matter_id']}"
    origin = str(a["origin"] or "")
    if origin.startswith("item:"):
        return U.stable_key(item_key=origin[5:]) or f"action/{a['idempotency_key']}"
    return f"action/{a['idempotency_key']}"


def sync_items(db) -> int:
    """Insert the mac_item rows that are missing. Returns how many were added."""
    now = db.now()
    added = 0
    with db.tx() as c:
        for a in c.execute(
            "SELECT * FROM engine_action WHERE type IN ('calendar_event','reminder') AND state='done'"
            " AND external_id IS NOT NULL AND external_id <> ''"
        ).fetchall():
            try:
                p = json.loads(a["payload"] or "{}")
                res = json.loads(a["result"] or "{}")
            except ValueError:
                continue
            kind = "event" if a["type"] == "calendar_event" else "reminder"
            day = str(p.get("start") or p.get("due") or "")[:10] or None
            owner = "owner" if res.get("owner") == "owner" else "harbor"
            state = "removed" if res.get("removed_by_task") else "active"
            cur = c.execute(
                "INSERT OR IGNORE INTO mac_item (scope, kind, target, stable_key, external_id, url,"
                " owner, title, day, matter_id, action_id, source, last_upsert, state, created_at,"
                " updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,'engine',?,?,?,?)",
                (
                    a["scope"],
                    kind,
                    "family" if p.get("target") == "family" else "default",
                    _key_of_action(a),
                    a["external_id"],
                    f"harbor://action/{a['idempotency_key']}" if owner == "harbor" else None,
                    owner,
                    str(p.get("title") or "")[:200],
                    day,
                    a["matter_id"],
                    a["action_id"],
                    res.get("upsert")
                    if res.get("upsert") in ("created", "updated", "unchanged", "linked")
                    else "created",
                    state,
                    a["created_at"],
                    now,
                ),
            )
            added += cur.rowcount
        for s in c.execute(
            "SELECT * FROM school_calendar_event WHERE state='added' AND external_id IS NOT NULL"
        ).fetchall():
            cur = c.execute(
                "INSERT OR IGNORE INTO mac_item (scope, kind, target, stable_key, external_id, url,"
                " owner, title, day, source, created_at, updated_at)"
                " VALUES (?,'event','family',?,?,?,'harbor',?,?,'school',?,?)",
                (
                    s["scope"],
                    f"school/{s['record_key']}",
                    s["external_id"],
                    f"harbor://action/{s['record_key']}",
                    str(s["title"] or "")[:200],
                    s["event_date"],
                    s["created_at"],
                    now,
                ),
            )
            added += cur.rowcount
    return added


# ---- scan -----------------------------------------------------------------------------------------


def _groups(items: list[dict], same) -> list[list[dict]]:
    """Connected components of `same` (union-find over the pairs)."""
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if same(items[i], items[j]):
                parent[find(i)] = find(j)
    out: dict[int, list[dict]] = {}
    for i, it in enumerate(items):
        out.setdefault(find(i), []).append(it)
    return [g for g in out.values() if len(g) > 1]


def _detail(it: dict) -> tuple:
    """Keep the newest with most detail: a timed event over an all-day one, a longer title, newer."""
    return (
        1 if "T" in (it.get("start") or "") else 0,
        len(it.get("title") or ""),
        it.get("created_at") or "",
    )


def _items(db, scope: str, today: date, back_days: int | None = None) -> list[dict]:
    rows = db.query(
        "SELECT i.*, a.payload AS a_payload, a.idempotency_key AS a_key,"
        " s.start_at AS s_start, s.record_key AS s_key"
        " FROM mac_item i LEFT JOIN engine_action a ON a.action_id = i.action_id"
        " LEFT JOIN school_calendar_event s ON i.source='school' AND i.stable_key = 'school/' || s.record_key"
        " WHERE i.scope=? AND i.owner='harbor' AND i.state='active'",
        (scope,),
    )
    out = []
    for r in rows:
        try:
            p = json.loads(r["a_payload"] or "{}")
        except ValueError:
            p = {}
        day = r["day"]
        if not day:
            continue
        if back_days is not None:  # task 0141: the auto pass also tidies recent past copies
            if day < (today - timedelta(days=back_days)).isoformat():
                continue
        elif r["kind"] == "event" and day < today.isoformat():
            continue
        elif r["kind"] == "reminder" and day < (today - timedelta(days=REMINDER_BACK_DAYS)).isoformat():
            continue
        key = r["a_key"] if r["source"] != "school" else r["s_key"]
        out.append(
            {
                "ref": f"item:{r['item_id']}",
                "item_id": r["item_id"],
                "kind": r["kind"],
                "type": "calendar_event" if r["kind"] == "event" else "reminder",
                "target": r["target"],
                "title": r["title"],
                "day": day,
                "start": str(p.get("start") or r["s_start"] or ""),
                "external_id": r["external_id"],
                "key": key,
                "skey": r["stable_key"],  # task 0141: the source item (moved-appointment rule)
                "created_at": r["created_at"],
            }
        )
    return out


MOVED_DAYS = 3  # the upsert's moved-appointment window (start day -3 .. +3)


def _days_apart(a: dict, b: dict) -> int | None:
    try:
        return abs((date.fromisoformat(a["day"][:10]) - date.fromisoformat(b["day"][:10])).days)
    except (TypeError, ValueError):
        return None


def _hhmm(it: dict) -> str | None:
    """'14:15' for a timed event, None for an all-day one (or no time known)."""
    st = str(it.get("start") or "")
    return st[11:16] if len(st) >= 16 and "T" in st else None


SHORT_TITLE = 6  # normalized words: the name rule reads only this many words of a long title
REMINDER_SPREAD_DAYS = 7  # one to-do written again within a week (Fitly: 5 days; seguro coche: 6)


def _is_datey(tok: str) -> bool:
    return tok.isdigit() or tok in set(U._DATE_WORDS.values())


def _names(title, other) -> set[str]:
    """What names the thing. A short title: every name (mac_upsert.name_tokens). A long newsletter
    title also carries a description full of capitalised words ("Families invited" / "Familias
    invitadas") that misfires, so only names among its first SHORT_TITLE words count (the child
    label, the event's own name), plus every number, weekday and month anywhere in it."""
    names = U.name_tokens(title, other)
    toks = U.normalize_tokens(title)
    if len(toks) <= SHORT_TITLE:
        return names
    head = {U._canon(t) for t in toks[:SHORT_TITLE]} | set(toks[:SHORT_TITLE])
    return {t for t in names if _is_datey(t) or t in head}


def hard_different(ta, tb) -> bool:
    """Each title names something the other lacks (Dec 16 vs Dec 18, Visa vs Nova, Nora vs Stefanie):
    never one thing, whatever a model says (review 0141: long titles too)."""
    na, nb = _names(ta, tb), _names(tb, ta)
    if not na or not nb:
        return False
    return bool(na - U._tokens(tb)) and bool(nb - U._tokens(ta))


def _alike(ta, tb) -> bool:
    return U.similar(ta, tb, loose=True) or (U.no_school_like(ta) and U.no_school_like(tb))


def _same_event(a: dict, b: dict) -> bool:
    """Candidates only: every set is checked live and grouped by a model before anything changes."""
    if hard_different(a["title"], b["title"]):
        return False
    if a["day"] == b["day"]:
        # task 0141: the same start time, or one of them all-day; two different times are two events
        ta, tb = _hhmm(a), _hhmm(b)
        if ta and tb and ta != tb:
            return False
        return _alike(a["title"], b["title"])
    # task 0139: the upsert never merges two different stable keys (strict rule), so a rescheduled
    # appointment from a second email (Rivera) is a second event with the same title a few days
    # away. Word-for-word title within the moved window.
    # review 0141: only timed appointments (an all-day "Fall Break" per day is not a moved one)
    apart = _days_apart(a, b)
    toks = U.normalize_tokens(a["title"])
    return (
        apart is not None
        and apart <= MOVED_DAYS
        and bool(_hhmm(a))
        and bool(_hhmm(b))
        and bool(toks)
        and toks == U.normalize_tokens(b["title"])
    )


def _plain_names(title, other) -> set[str]:
    return {t for t in U.name_tokens(title, other) if not t.isdigit()}


def _same_reminder(a: dict, b: dict) -> bool:
    """One to-do written twice (candidates; the model groups them): loosely similar titles, or a
    shared name (Fitly, Dana). Short titles naming different things never (Visa vs Nova)."""
    ta, tb = a["title"], b["title"]
    if hard_different(ta, tb):
        return False
    apart = _days_apart(a, b)
    if apart is None or apart > REMINDER_SPREAD_DAYS:
        return False  # "Pay Fitly" Nov 1 and Dec 1 are two payments
    if U.similar(ta, tb, loose=True):
        return True
    return bool(_plain_names(ta, tb) & _plain_names(tb, ta))


def find_sets(items: list[dict]) -> list[dict]:
    """Pure: duplicate sets [{kind, day, members, keep}] from Harbor's own items."""
    sets = []
    for kind in ("event", "reminder"):
        for target in sorted({i["target"] for i in items if i["kind"] == kind}):
            these = [i for i in items if i["kind"] == kind and i["target"] == target]
            # integration 0138: the upsert's fixed matcher, so "Dec 16"/"Dec 18", "Visa"/"Nova" or
            # "Nora"/"Stefanie" are never offered as one set (no key rule here: the sets this scan exists
            # for came from different emails, and the owner confirms each one with [Merge])
            same = _same_event if kind == "event" else _same_reminder
            for g in _groups(these, same):
                keep = max(g, key=_detail)
                g = sorted(g, key=lambda x: x["ref"])
                sets.append(
                    {"kind": kind, "day": min(x["day"] for x in g), "members": g, "keep": keep["ref"]}
                )
    return sets


def scan(db, scope: str, today: date | None = None, back_days: int | None = None) -> list[int]:
    """Refresh mac_item, then record the duplicate sets not seen before. Returns the open dup ids.
    `back_days` (task 0141, the auto pass): also sets of the last N days (past copies too)."""
    today = today or db.clock().date()
    sync_items(db)
    found = find_sets(_items(db, scope, today, back_days))
    now = db.now()
    fps = []
    with db.tx() as c:
        for s in found:
            fp = hashlib.sha256("|".join(m["ref"] for m in s["members"]).encode()).hexdigest()
            fps.append(fp)
            c.execute(
                "INSERT OR IGNORE INTO mac_duplicate (scope, kind, day, fingerprint, members, keep_ref,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    scope,
                    s["kind"],
                    s["day"],
                    fp,
                    json.dumps(s["members"], ensure_ascii=False, sort_keys=True),
                    s["keep"],
                    now,
                    now,
                ),
            )
        # an open set that is no longer found (merged by hand, grown into a bigger set, past)
        for r in c.execute(
            "SELECT dup_id, fingerprint FROM mac_duplicate WHERE scope=? AND state='open'", (scope,)
        ).fetchall():
            if r["fingerprint"] not in fps:
                c.execute(
                    "UPDATE mac_duplicate SET state='dismissed', result=?, updated_at=? WHERE dup_id=?",
                    (json.dumps({"reason": "no longer found"}), now, r["dup_id"]),
                )
    return [
        int(r[0])
        for r in db.query(
            "SELECT dup_id FROM mac_duplicate WHERE scope=? AND state='open' ORDER BY day, dup_id", (scope,)
        )
    ]


# ---- the digest section (WP4 calls this) -----------------------------------------------------------


def _short(title, n: int = 40) -> str:
    t = " ".join(str(title or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _when(m: dict) -> str:
    """'Nov 23' or 'Nov 23 14:15' (an event's start time when it has one)."""
    try:
        d = date.fromisoformat(str(m.get("day") or "")[:10]).strftime("%b %-d")
    except ValueError:
        return ""
    start = str(m.get("start") or "")
    return f"{d} {start[11:16]}" if m.get("kind") == "event" and len(start) >= 16 and "T" in start else d


def digest_section(db, scope: str, today: date | None = None) -> tuple[str, list[str], dict | None] | None:
    """('Duplicates in your calendar', lines, reply_markup) or None when there is nothing. One line per
    set listing every copy with its date, the kept one (most detail) first, and one [Merge n]
    button per set (at most MAX_SETS). Only Harbor's own items are ever removed."""
    ids = scan(db, scope, today)
    if not ids:
        return None
    lines, buttons = [], []
    for n, dup_id in enumerate(ids[:MAX_SETS], 1):
        r = db.one("SELECT * FROM mac_duplicate WHERE dup_id=?", (dup_id,))
        members = json.loads(r["members"])
        what = "calendar" if r["kind"] == "event" else "reminders"
        # every member with its date, the kept one first (review 0138: he sees what Merge removes)
        ordered = sorted(members, key=lambda m: m["ref"] != r["keep_ref"])
        cap = max(18, 120 // len(ordered))  # the digest line stays under WP4's 200 characters
        each = "; ".join(f'"{_short(m["title"], cap)}" {_when(m)}' for m in ordered)
        lines.append(f"{n}. {what}, {len(members)} copies: {each} (Merge keeps the first)")
        buttons.append({"text": f"Merge {n}", "callback_data": f"{CB_MERGE}{dup_id}"})
    if len(ids) > MAX_SETS:
        lines.append(f"... and {len(ids) - MAX_SETS} more next time.")
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return "Duplicates Shelly added to your calendar", lines, {"inline_keyboard": rows}


# ---- merge ------------------------------------------------------------------------------------------


def is_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(CB_MERGE)


def merge(co, dup_id: int, actor: str) -> str:
    """[Merge]: one worker task removes the extras (never the kept one, never his)."""
    db = co.db
    with db.tx() as c:
        r = c.execute("SELECT * FROM mac_duplicate WHERE dup_id=?", (int(dup_id),)).fetchone()
        if r is None:
            return "Unknown duplicate set."
        if r["state"] != "open":
            return f"Already {r['state']}."
        c.execute(
            "UPDATE mac_duplicate SET state='merging', updated_at=? WHERE dup_id=?", (db.now(), r["dup_id"])
        )
    email = co.email
    conv = email._conversation()
    tid = email._task(conv, {"engine": "undo", "merge": int(dup_id)})
    with db.tx() as c:
        c.execute(
            "INSERT INTO engine_task (task_id, caller, scope, owner, mode, action_id, created_at)"
            " VALUES (?, 'shelly', ?, 'owner', 'undo', NULL, ?)",
            (tid, r["scope"], db.now()),
        )
        c.execute("UPDATE mac_duplicate SET task_id=? WHERE dup_id=?", (tid, r["dup_id"]))
    db.audit(actor, "calendar.merge", "queued", entity=f"mac_duplicate:{dup_id}", metadata={"task_id": tid})
    n = len(json.loads(r["members"])) - 1
    return f"Removing {n} duplicate{'s' if n != 1 else ''}."


def merge_lease(c, et) -> dict | None:
    """The lease of a merge task (email_path._undo_lease with no action id), or None if it is not one.
    Task 0141: an automatic merge (`confirm`) carries every member (the worker reads them live,
    asks the model, keeps the richest and folds the others' details into it); an undo (`unmerge`)
    carries the snapshots of the removed copies."""
    t = c.execute("SELECT prompt FROM task WHERE task_id=?", (et["task_id"],)).fetchone()
    try:
        spec = json.loads(t["prompt"]) if t is not None else {}
    except ValueError:
        return None
    if not isinstance(spec, dict):
        return None
    if isinstance(spec.get("unmerge"), int):
        r = c.execute("SELECT * FROM mac_duplicate WHERE dup_id=?", (spec["unmerge"],)).fetchone()
        res = _result_of(r)
        if r is None or r["state"] != "merged" or res.get("undo") != "queued":
            return {"mode": "closed", "action_id": None, "decision": "missing"}
        back = set(res.get("restored_refs") or [])
        return {
            "mode": "undo",
            "action_id": None,
            "unmerge": r["dup_id"],
            "restore": [x for x in res.get("removed") or [] if x.get("ref") not in back],
            "keep": res.get("keep") or {},
            "keeps": res.get("keeps") or [],
        }
    if not isinstance(spec.get("merge"), int):
        return None
    r = c.execute("SELECT * FROM mac_duplicate WHERE dup_id=?", (spec["merge"],)).fetchone()
    if r is None or r["state"] != "merging":
        return {"mode": "closed", "action_id": None, "decision": "missing"}
    members = json.loads(r["members"])
    if spec.get("confirm"):
        return {
            "mode": "undo",
            "action_id": None,
            "merge": r["dup_id"],
            "confirm": True,
            "members": [
                {
                    k: m.get(k)
                    for k in (
                        "ref", "type", "key", "skey", "external_id", "target", "title", "day", "start",
                        "kind", "created_at",
                    )
                }
                for m in members
                if m.get("key") and m.get("external_id")
            ],
            "drops": [],
        }
    drops = [
        {
            "ref": m["ref"],
            "type": m["type"],
            "key": m["key"],
            "external_id": m["external_id"],
            "target": m["target"],
        }
        for m in members
        if m["ref"] != r["keep_ref"] and m.get("key")
    ]
    return {"mode": "undo", "action_id": None, "merge": r["dup_id"], "drops": drops}


def _result_of(r) -> dict:
    if r is None:
        return {}
    try:
        v = json.loads(r["result"] or "{}")
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def record_merge(co, et, ok: bool, rep: dict, error: str | None) -> None:
    """The worker's report of a merge: per removed member state, mac_item marked, one line."""
    db = co.db
    if isinstance(rep.get("unmerge"), int):
        return record_unmerge(co, et, ok, rep, error)
    dup_id = rep.get("merge")
    r = db.one("SELECT * FROM mac_duplicate WHERE dup_id=?", (dup_id,)) if isinstance(dup_id, int) else None
    if r is None:
        return
    if rep.get("auto"):
        return record_auto(co, r, ok, rep, error)
    results = rep.get("results") if isinstance(rep.get("results"), list) else []
    gone = [x["ref"] for x in results if isinstance(x, dict) and x.get("state") == "removed"]
    state = "merged" if ok and results and len(gone) == len(results) else "failed"
    now = db.now()
    with db.tx() as c:
        c.execute(
            "UPDATE mac_duplicate SET state=?, result=?, updated_at=? WHERE dup_id=?",
            (state, json.dumps(results, sort_keys=True)[:4000], now, r["dup_id"]),
        )
        for ref in gone:
            if ref.startswith("item:") and ref[5:].isdigit():
                c.execute(
                    "UPDATE mac_item SET state='merged', updated_at=? WHERE item_id=?", (now, int(ref[5:]))
                )
    members = json.loads(r["members"])
    keep = next((m for m in members if m["ref"] == r["keep_ref"]), members[0])
    text = (
        f'Merged: kept "{keep["title"][:80]}", removed {len(gone)} duplicate(s).'
        if state == "merged"
        else f'Could not remove every duplicate of "{keep["title"][:80]}" ({len(gone)} of {len(results)}): '
        f"{error or 'see the calendar'}."
    )
    try:
        email = co.email
        email._say(et["task_id"], text)
    except Exception:  # noqa: BLE001 - the record stays; the line is best effort
        log.exception("merge line not posted")


# ---- task 0138: WP4's digest System section (quiet.SYSTEM_PROVIDERS / register_digest_action) -------

PROVIDER = "calendar_dupes"  # quiet.SYSTEM_PROVIDERS name; refs are calendar_dupes:<dup_id>
ACTION = "merge_dupes"  # the digest's one [Merge duplicates] button (quiet.DIGEST_ACTIONS)


def digest_items(c, person: str, scope: str, now, tz: str) -> list[dict]:
    """WP4 System-section provider: one line per open duplicate set (built by `digest_section`),
    each with the [Merge duplicates] action. Needs the Database (the scan refreshes mac_item and
    mac_duplicate); a bare sqlite3 connection (preview/consolidation paths) gives nothing."""
    import sqlite3
    from zoneinfo import ZoneInfo

    from agent_harbor.awareness import switches as SW

    if isinstance(c, sqlite3.Connection) or not SW.enabled("card_binding"):  # WP3 ships on card_binding
        return []
    if auto_on():  # task 0141: duplicates are merged by Shelly; the digest reports what she did
        return merged_items(c, person, scope, now, tz)
    try:
        today = now.astimezone(ZoneInfo(tz)).date()
    except Exception:  # noqa: BLE001 - an unknown zone: the UTC date
        today = now.date()
    sec = digest_section(c, scope, today)
    if sec is None:
        return []
    _title, lines, markup = sec
    ids = [
        b["callback_data"][len(CB_MERGE) :]
        for row in (markup or {}).get("inline_keyboard", [])
        for b in row
        if str(b.get("callback_data", "")).startswith(CB_MERGE)
    ]
    out = []
    for dup_id, line in zip(ids, lines, strict=False):  # a trailing "... more" line has no id
        text = line.split(". ", 1)[1] if ". " in line[:4] else line
        out.append({"ref": f"{PROVIDER}:{dup_id}", "text": f"Duplicate {text}", "action": ACTION})
    return out


def merge_all(co, scope: str, actor: str) -> str:
    """[Merge duplicates] on the digest: recompute the open sets NOW (never trust the digest text),
    then queue one merge task per set (merge() removes only Harbor's own extras, never his)."""
    ids = scan(co.db, scope)
    if not ids:
        return "No duplicates left."
    notes = [merge(co, dup_id, actor) for dup_id in ids[:MAX_SETS]]
    queued = sum(1 for n in notes if n.startswith("Removing"))
    return f"Merging {queued} duplicate set{'s' if queued != 1 else ''}."


def register_digest(co) -> None:
    """Called once by the coordinator (service.Coordinator): the provider and the action. The
    action needs the coordinator (merge queues a worker task), so it is registered at runtime."""
    from agent_harbor import quiet as Q

    Q.register_system_provider(PROVIDER, digest_items)
    Q.register_digest_action(
        ACTION, "Merge duplicates", lambda db, person, scope, actor, now: merge_all(co, scope, actor)
    )
    # task 0141: one [Undo <title>] per merge reported in the digest (undom_<dup_id>)
    Q.register_digest_action_prefix(
        UNDO_PREFIX,
        lambda arg: undo_label(co.db, arg),
        lambda db, person, scope, actor, now, arg: undo_merge(co, int(arg), actor),
    )


# ==== task 0141: Shelly merges duplicates herself ===================================================
#
# Shelly fixes duplicates without asking. Every tidy tick
# (tidy.py) scans Harbor's own events and reminders (the last AUTO_BACK_DAYS too) and queues ONE
# worker task per new set with `confirm`: the worker reads each copy live, refuses anything without
# Harbor's URL, asks Sonnet whether they are the same thing (confidence >= worker threshold), keeps
# the richest copy, folds the others' details into its notes, removes the rest and reports
# snapshots of what it removed. A set the model does not confirm is dismissed and never shown.
# The digest says "Merged 3 copies of Fall Break" with an [Undo] that recreates the removed copies.

AUTO_SWITCH = "self_tidy"
AUTO_BACK_DAYS = 30
AUTO_MAX_QUEUED = 6  # merge tasks per tick
UNDO_PREFIX = "undom"  # digest action undom_<dup_id>
REPORT_WINDOW_S = 26 * 3600


def auto_on() -> bool:
    from agent_harbor.awareness import switches as SW

    try:
        return SW.enabled(AUTO_SWITCH) and SW.enabled("card_binding")
    except Exception:  # noqa: BLE001
        return False


def auto_queue(co, scope: str, now=None) -> list[int]:
    """Queue a confirming merge for every open set without a task. Returns the dup ids queued."""
    db = co.db
    now = now or db.clock()
    today = now.date()
    _expire_stuck(db, scope, now)
    if not _budget_ok(db, now):
        return []  # the model check is real API money: the $100 guard applies (review 0141)
    ids = scan(db, scope, today, back_days=AUTO_BACK_DAYS)
    busy = db.one(
        "SELECT COUNT(*) AS n FROM mac_duplicate WHERE scope=? AND state='merging'", (scope,)
    )
    room = max(0, AUTO_MAX_QUEUED - int(busy["n"] if busy else 0))
    queued = []
    for dup_id in ids[:room]:
        with db.tx() as c:
            r = c.execute("SELECT * FROM mac_duplicate WHERE dup_id=?", (dup_id,)).fetchone()
            if r is None or r["state"] != "open":
                continue
            prior = _result_of(r)
            c.execute(
                "UPDATE mac_duplicate SET state='merging', result=?, updated_at=? WHERE dup_id=?",
                (json.dumps({"auto": True, "retries": int(prior.get("retries") or 0)}), db.now(), dup_id),
            )
        email = co.email
        tid = email._task(email._conversation(), {"engine": "undo", "merge": int(dup_id), "confirm": True})
        with db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, action_id, created_at)"
                " VALUES (?, 'shelly', ?, 'owner', 'undo', NULL, ?)",
                (tid, scope, db.now()),
            )
            c.execute("UPDATE mac_duplicate SET task_id=? WHERE dup_id=?", (tid, dup_id))
        db.audit("agent:shelly", "calendar.auto_merge", "queued", entity=f"mac_duplicate:{dup_id}",
                 metadata={"task_id": tid})
        queued.append(dup_id)
    return queued


STUCK_S = 6 * 3600
RETRY_AFTER_S = 24 * 3600
MAX_RETRIES = 2


def _expire_stuck(db, scope: str, now) -> int:
    """An automatic merge whose task never reported (worker crash, cancelled task) ends `failed`
    after STUCK_S, so the queue never fills up with dead sets."""
    from agent_harbor.db.repository import iso

    n = 0
    with db.tx() as c:
        for r in c.execute(
            "SELECT dup_id, result FROM mac_duplicate WHERE scope=? AND state='merging' AND updated_at<?",
            (scope, iso(now - timedelta(seconds=STUCK_S))),
        ).fetchall():
            res = _result_of(r)
            if not res.get("auto"):
                continue
            res.update({"verdict": "error", "reason": "the merge task never reported"})
            c.execute(
                "UPDATE mac_duplicate SET state='failed', result=?, updated_at=? WHERE dup_id=?",
                (json.dumps(res, ensure_ascii=False, sort_keys=True), iso(now), r["dup_id"]),
            )
            n += 1
        # a failed automatic merge (API down, a read that timed out) is tried again a day later, twice
        for r in c.execute(
            "SELECT dup_id, result FROM mac_duplicate WHERE scope=? AND state='failed' AND updated_at<?",
            (scope, iso(now - timedelta(seconds=RETRY_AFTER_S))),
        ).fetchall():
            res = _result_of(r)
            if not res.get("auto") or int(res.get("retries") or 0) >= MAX_RETRIES:
                continue
            res["retries"] = int(res.get("retries") or 0) + 1
            c.execute(
                "UPDATE mac_duplicate SET state='open', task_id=NULL, result=?, updated_at=? WHERE dup_id=?",
                (json.dumps(res, ensure_ascii=False, sort_keys=True), iso(now), r["dup_id"]),
            )
    return n


def _budget_ok(db, now) -> bool:
    try:
        from agent_harbor.usage import budget as B

        return B.status(db, now).level != "over"
    except Exception:  # noqa: BLE001 - unreadable guard: no model call
        log.exception("merge budget check failed")
        return False


def record_auto(co, r, ok: bool, rep: dict, error: str | None) -> None:
    """The worker's report of an automatic merge. Silent: the digest reports merges.
    rep: {auto, verdict: merged|not_same|gone|refused|error, keep: {ref, title, before{notes,
    location}}, removed: [snapshot...], results: [...], reason, confidence}."""
    db = co.db
    verdict = str(rep.get("verdict") or ("error" if not ok else ""))
    removed = rep.get("removed") if isinstance(rep.get("removed"), list) else []
    now = db.now()
    out = {
        "auto": True,
        "retries": int(_result_of(r).get("retries") or 0),
        "verdict": verdict,
        "reason": str(rep.get("reason") or error or "")[:300],
        "confidence": rep.get("confidence"),
        "keep": rep.get("keep") or {},
        "keeps": rep.get("keeps") or [],
        "skipped": (rep.get("skipped") or [])[:10],
        "removed": removed,  # never cut: the snapshots are what [Undo] needs (review 0141)
        "results": rep.get("results") or [],
    }
    if verdict == "merged" and removed:
        state = "merged"
    elif verdict in ("not_same", "gone", "refused"):
        state = "dismissed"  # low confidence or nothing left: never shown, never retried
    else:
        state = "failed"
    with db.tx() as c:
        c.execute(
            "UPDATE mac_duplicate SET state=?, result=?, keep_ref=COALESCE(?, keep_ref), updated_at=?"
            " WHERE dup_id=?",
            (state, json.dumps(out, ensure_ascii=False, sort_keys=True),
             (rep.get("keep") or {}).get("ref"), now, r["dup_id"]),
        )
        for x in removed:
            ref = str(x.get("ref") or "")
            if ref.startswith("item:") and ref[5:].isdigit():
                c.execute(
                    "UPDATE mac_item SET state='merged', updated_at=? WHERE item_id=?", (now, int(ref[5:]))
                )
        for ref in rep.get("gone") or []:
            ref = str(ref)
            if ref.startswith("item:") and ref[5:].isdigit():
                c.execute(
                    "UPDATE mac_item SET state='removed', updated_at=? WHERE item_id=?", (now, int(ref[5:]))
                )
    if isinstance(rep.get("usage"), dict) and rep.get("model"):
        _ledger(db, et_task=r["task_id"], model=str(rep["model"]), usage=rep["usage"])
    db.audit("agent:shelly", "calendar.auto_merge", state, entity=f"mac_duplicate:{r['dup_id']}",
             metadata={"verdict": verdict, "removed": len(removed), "reason": out["reason"][:200]})


def _ledger(db, *, et_task, model: str, usage: dict) -> None:
    """The merge check's API call as a REAL ledger row (counts against the $100 budget guard)."""
    try:
        from agent_harbor.usage import ledger as L

        u = L.Usage(**{k: L._int(usage.get(k)) for k in L.Usage.__dataclass_fields__})
        L.record_call(db, path="other", model=model[:100], cost_kind="real", usage=u, agent="mini-worker",
                      task_id=et_task, status="ok")
    except Exception:  # noqa: BLE001 - the ledger never costs the merge record
        log.exception("merge ledger row failed")


def _keep_title(r) -> str:
    res = _result_of(r)
    t = (res.get("keep") or {}).get("title")
    if not t:
        members = json.loads(r["members"] or "[]")
        keep = next((m for m in members if m["ref"] == r["keep_ref"]), members[0] if members else {})
        t = keep.get("title") or "?"
    return _clean_title(t)


def _clean_title(t) -> str:
    """'Maya and Stefanie: Spring Break: no school March 1-5.' -> 'Spring Break' (a short name for
    one digest line): drop a leading child label, keep the first segment."""
    t = " ".join(str(t or "").split())
    parts = [p.strip() for p in t.split(":") if p.strip()]
    if len(parts) >= 2 and len(parts[0].split()) <= 3 and parts[0][:1].isupper():
        parts = parts[1:]
    return _short(parts[0] if parts else t, 40).rstrip(".")


def merged_items(c, person: str, scope: str, now, tz: str) -> list[dict]:
    """Digest lines: merges done since the last day, each with its [Undo]."""
    from agent_harbor.db.repository import iso

    since = iso(now - timedelta(seconds=REPORT_WINDOW_S))
    out = []
    for r in c.query(
        "SELECT * FROM mac_duplicate WHERE scope=? AND state IN ('merged','failed') AND updated_at>=?"
        " ORDER BY dup_id",
        (scope, since),
    ):
        res = _result_of(r)
        if not res.get("auto") or res.get("undo") == "done":
            continue
        if r["state"] == "failed" or res.get("undo") == "failed":
            what = "the merged copies" if res.get("undo") == "failed" else "the copies"
            verb = "put back" if res.get("undo") == "failed" else "merge"
            line = {
                "ref": f"{PROVIDER}:{r['dup_id']}",
                "text": f"Could not {verb} {what} of {_keep_title(r)}; left as they are",
            }
            if res.get("undo") == "failed":
                line["action"] = f"{UNDO_PREFIX}_{r['dup_id']}"
            out.append(line)
            continue
        if res.get("undo"):
            continue
        n = len(res.get("removed") or []) + max(1, len(res.get("keeps") or []))
        what = "copies" if r["kind"] == "event" else "reminders"
        out.append(
            {
                "ref": f"{PROVIDER}:{r['dup_id']}",
                "text": f"Merged {n} {what} of {_keep_title(r)}",
                "action": f"{UNDO_PREFIX}_{r['dup_id']}",
            }
        )
    return out


def undo_label(db, arg) -> str | None:
    try:
        r = db.one("SELECT * FROM mac_duplicate WHERE dup_id=?", (int(arg),))
    except (TypeError, ValueError):
        return None
    if r is None:
        return None
    return f"Undo {_short(_keep_title(r), 22)}"


def undo_merge(co, dup_id: int, actor: str) -> str:
    """[Undo] of an automatic merge: one worker task recreates the removed copies (and puts the kept
    copy's notes back as they were)."""
    db = co.db
    with db.tx() as c:
        r = c.execute("SELECT * FROM mac_duplicate WHERE dup_id=?", (int(dup_id),)).fetchone()
        if r is None:
            return "Unknown merge."
        res = _result_of(r)
        if r["state"] != "merged" or not res.get("auto"):
            return "Nothing to undo there."
        if res.get("undo") in ("done", "queued"):
            return "Already undone." if res.get("undo") == "done" else "Undo already running."
        res["undo"] = "queued"  # a failed undo is retried for the copies not yet back
        c.execute(
            "UPDATE mac_duplicate SET result=?, updated_at=? WHERE dup_id=?",
            (json.dumps(res, ensure_ascii=False, sort_keys=True), db.now(), r["dup_id"]),
        )
    email = co.email
    tid = email._task(email._conversation(), {"engine": "undo", "unmerge": int(dup_id)})
    with db.tx() as c:
        c.execute(
            "INSERT INTO engine_task (task_id, caller, scope, owner, mode, action_id, created_at)"
            " VALUES (?, 'shelly', ?, 'owner', 'undo', NULL, ?)",
            (tid, r["scope"], db.now()),
        )
    db.audit(actor, "calendar.unmerge", "queued", entity=f"mac_duplicate:{dup_id}", metadata={"task_id": tid})
    return f"Putting back the merged copies of {_keep_title(r)}."


def record_unmerge(co, et, ok: bool, rep: dict, error: str | None) -> None:
    db = co.db
    r = db.one("SELECT * FROM mac_duplicate WHERE dup_id=?", (rep.get("unmerge"),))
    if r is None:
        return
    res = _result_of(r)
    results = rep.get("results") if isinstance(rep.get("results"), list) else []
    back = [x for x in results if isinstance(x, dict) and x.get("state") == "restored"]
    restored = sorted(set(res.get("restored_refs") or []) | {str(x.get("ref")) for x in back})
    res["restored_refs"] = restored
    res["undo"] = "done" if len(restored) >= len(res.get("removed") or []) else "failed"
    res["undo_results"] = results
    with db.tx() as c:
        for ref in restored:  # the restored copies have new ids nothing tracks; the old rows are gone
            if ref.startswith("item:") and ref[5:].isdigit():
                c.execute(
                    "UPDATE mac_item SET state='removed', updated_at=? WHERE item_id=?",
                    (db.now(), int(ref[5:])),
                )
        c.execute(
            "UPDATE mac_duplicate SET result=?, updated_at=? WHERE dup_id=?",
            (json.dumps(res, ensure_ascii=False, sort_keys=True), db.now(), r["dup_id"]),
        )
    title = _keep_title(r)
    text = (
        f"Undone: the {len(back)} merged copies of {title} are back."
        if res["undo"] == "done"
        else f"Could not put back every copy of {title} ({len(back)} of {len(results)}): "
        f"{error or 'see the calendar'}."
    )
    try:
        co.email._say(et["task_id"], text)
    except Exception:  # noqa: BLE001
        log.exception("unmerge line not posted")
