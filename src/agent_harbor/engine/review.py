"""The weekly review and the rejected-proposal report (W22, task 0056; PA decision 6, 1.4, 5.3).

Built by code from the tables, never by a model (CLAUDE.md Rule 1; PA 1.4):
- Sunday 18:00 local, in the Matters topic, once per ISO week (table `engine_review`), and only
  when there is something to say (like the daily digest, decision 6).
- Sections: jobs and watchers (active, failing, runs this week), rules learned (new, removed,
  the busiest, the ones that never fired), budget (cost of the week's runs, engine part apart),
  matters closed, and the rejected proposals.
- Rejected proposals (PA 5.3) are the injection alarm: every `engine.rejected` audit row (an
  action type not allowed, a level above the policy, a target outside the allowed set), listed
  with the email that caused it. `/rules rejected` shows the same report at any time.
- Task 0087 (A6, design 6.6) "what I learned": facts waiting for him (from others' mail or web,
  backfill candidates) with [Accept] [Reject]; notes learned this week from his conversations
  (`inferred`/`observed`, active, "(learned)") with [Wrong]; consolidation and learning proposals
  about things he said ("Still true: ...?" [Yes] [No]); instructions and settings changed this week;
  trackers, one line each; attention (pushed, useful, not for me, categories moved). The lines
  carry the memory ids; `review_items` gives the gateway the items to put buttons on (the /memory
  buttons, hash-bound). Nothing here blocks anything; pending facts expire after 30 days
  (awareness/learn.expire_hourly).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import iso, parse_iso

REVIEW_DAY = 6  # Sunday (date.weekday())
REVIEW_AT = time(18, 0)
LATE_S = 6 * 3600  # a coordinator down at 18:00 still sends it the same evening, not on Monday
MAX_LINES = 8  # per section


def week_key(local_day) -> str:
    y, w, _ = local_day.isocalendar()
    return f"{y}-W{w:02d}"


def review_time(db, scope: str, tz: str) -> tuple[int, time, str]:
    """(weekday, time, zone) of the review: the `weekly_review.time` and `timezone` settings of
    the scope's person (task 0081), else Sunday 18:00 in `tz`."""
    from agent_harbor.awareness import settings as S

    person = S.person_for(db, scope)
    if not person:
        return REVIEW_DAY, REVIEW_AT, tz
    day, at = S.weekly_review_time(db, person, scope)
    h, m = at.split(":")
    return day, time(int(h), int(m)), S.timezone(db, person, scope, tz)


def review_due(db, scope: str, now: datetime, tz: str) -> str | None:
    """The ISO week whose review should go out now, or None."""
    day, at, tz = review_time(db, scope, tz)
    loc = now.astimezone(ZoneInfo(tz))
    if loc.weekday() != day:
        return None
    target = datetime.combine(loc.date(), at).replace(tzinfo=ZoneInfo(tz))
    if not (target <= loc <= target + timedelta(seconds=LATE_S)):
        return None
    week = week_key(loc.date())
    if db.one("SELECT 1 FROM engine_review WHERE scope=? AND week=?", (scope, week)):
        return None
    return week


def record_review(db, who, week: str, items: int) -> bool:
    """Mark the week handled (sent or empty). False if another round already did."""
    with db.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO engine_review (caller, scope, owner, week, items, sent_at)"
            " VALUES (?,?,?,?,?,?)",
            (who.caller, who.scope, who.owner, week, int(items), db.now()),
        )
        return cur.rowcount == 1


def rejected(db, scope: str, since: datetime, limit: int = 20) -> list[dict]:
    """The rejected proposals since `since`, newest first, with the email that caused each."""
    rows = db.query(
        "SELECT a.ts, a.entity, a.metadata FROM audit_event a WHERE a.operation='engine.rejected'"
        " AND a.ts > ? ORDER BY a.id DESC LIMIT ?",
        (iso(since), int(limit) * 3),
    )
    out = []
    for r in rows:
        try:
            meta = json.loads(r["metadata"] or "{}")
        except ValueError:
            meta = {}
        aid = (r["entity"] or "").removeprefix("engine_action:")
        act = (
            db.one("SELECT scope FROM engine_action WHERE action_id=?", (int(aid),))
            if aid.isdigit()
            else None
        )
        if act is not None and act["scope"] != scope:
            continue
        mid = str(meta.get("message_id") or "")
        mail = (
            db.one(
                "SELECT sender_address, subject FROM mail_item WHERE message_id=? AND scope=?",
                (mid, scope),
            )
            if mid
            else None
        )
        out.append(
            {
                "at": r["ts"],
                "type": str(meta.get("type") or "?")[:40],
                "reason": str(meta.get("reason") or "")[:160],
                "sender": mail["sender_address"] if mail is not None else "",
                "subject": mail["subject"] if mail is not None else "",
                "message_id": mid[:120],
            }
        )
        if len(out) >= limit:
            break
    return out


def rejected_report(db, scope: str, now: datetime, days: int = 7) -> str:
    items = rejected(db, scope, now - timedelta(days=days))
    if not items:
        return f"No rejected proposals in the last {days} days."
    lines = [
        f"Rejected proposals, last {days} days ({len(items)}). Shelly proposed something the rules do "
        "not allow; nothing was done. Many from one sender can mean an email trying to steer her:"
    ]
    lines += [_rejected_line(i) for i in items]
    return "\n".join(lines)


def _rejected_line(i: dict) -> str:
    src = ""
    if i["subject"] or i["sender"]:
        src = f' (email "{i["subject"][:60]}" from {i["sender"] or "unknown"})'
    elif i["message_id"]:
        src = f" (email {i['message_id'][:40]})"
    return f"- {i['type']}: {i['reason'] or 'not allowed'}{src}"


def build_review(db, scope: str, now: datetime, tz: str, since: datetime | None = None) -> tuple[str, int]:
    """(text, number of items). 0 items = nothing to say: no message."""
    since = since or (now - timedelta(days=7))
    z = ZoneInfo(tz)
    s_iso = iso(since)
    n = 0
    out = [f"Weekly review, {since.astimezone(z):%b %-d} to {now.astimezone(z):%b %-d}"]

    # jobs and watchers
    jobs = db.query(
        "SELECT job_id, kind, title, status FROM job WHERE scope=?"
        " AND status IN ('active','paused','failing') ORDER BY job_id",
        (scope,),
    )
    runs = db.one(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN r.state='failed' THEN 1 ELSE 0 END) AS failed FROM job_run r"
        " JOIN job j ON j.job_id = r.job_id WHERE j.scope=? AND r.fired_at > ?",
        (scope, s_iso),
    )
    failing = [j for j in jobs if j["status"] == "failing"]
    if jobs or (runs and runs["n"]):
        active = sum(1 for j in jobs if j["status"] == "active")
        paused = sum(1 for j in jobs if j["status"] == "paused")
        out.append(
            f"\nJobs: {active} active, {paused} paused, {len(failing)} failing; "
            f"{int(runs['n'] or 0)} runs this week ({int(runs['failed'] or 0)} failed)."
        )
        out += [f"- failing: job {j['job_id']} {j['title'][:80]}" for j in failing[:MAX_LINES]]
        n += 1 + len(failing)

    # rules learned (PA 4.4)
    new = db.query(
        "SELECT rule_id, domain, plain FROM rule WHERE scope=? AND created_at > ? AND status='active'"
        " ORDER BY rule_id",
        (scope, s_iso),
    )
    removed = db.one("SELECT COUNT(*) AS n FROM rule WHERE scope=? AND removed_at > ?", (scope, s_iso))["n"]
    total = db.one("SELECT COUNT(*) AS n FROM rule WHERE scope=? AND status='active'", (scope,))["n"]
    dead = db.query(
        "SELECT rule_id, plain FROM rule WHERE scope=? AND status='active' AND hits=0 AND created_at < ?"
        " ORDER BY rule_id LIMIT ?",
        (scope, iso(now - timedelta(days=30)), MAX_LINES),
    )
    if new or removed or dead:
        out.append(f"\nRules: {total} active, {len(new)} new, {removed} removed this week.")
        out += [f"- new {r['rule_id']} ({r['domain']}): {r['plain'][:100]}" for r in new[:MAX_LINES]]
        out += [f"- never used in 30 days: {r['rule_id']} {r['plain'][:80]}" for r in dead]
        n += len(new) + int(removed) + len(dead)
    top = db.query(
        "SELECT rule_id, plain, hits FROM rule WHERE scope=? AND status='active' AND last_hit_at > ?"
        " ORDER BY hits DESC LIMIT 3",
        (scope, s_iso),
    )
    if top:
        out.append(
            "Busiest rules: " + "; ".join(f"{r['rule_id']} {r['plain'][:50]} ({r['hits']})" for r in top)
        )

    # budget: cost of the week's runs (execution.cost_usd); the engine's own tasks apart
    cost = db.one(
        "SELECT COALESCE(SUM(e.cost_usd),0) AS all_usd,"
        " COALESCE(SUM(CASE WHEN t.capability_class LIKE 'engine_%' OR t.required_capability='engine_email'"
        " OR EXISTS (SELECT 1 FROM job_run r WHERE r.task_id = t.task_id) THEN e.cost_usd END),0) AS eng_usd,"
        " COUNT(*) AS runs FROM execution e JOIN task t ON t.task_id = e.task_id"
        " WHERE COALESCE(e.ended_at, e.leased_at) > ?",
        (s_iso,),
    )
    if cost and cost["runs"]:
        out.append(
            f"\nBudget: {int(cost['runs'])} Claude runs, ${float(cost['all_usd']):.2f} reported "
            f"(engine ${float(cost['eng_usd']):.2f})."
        )
        n += 1

    # matters closed this week
    closed = db.one(
        "SELECT COUNT(*) AS n FROM matter WHERE scope=? AND state IN ('done','dropped') AND closed_at > ?",
        (scope, s_iso),
    )
    if closed and closed["n"]:
        out.append(f"\nMatters closed this week: {int(closed['n'])}.")
        n += 1

    # profile proposals (task 0070): each follows the review as its own card with [Approve] [Reject]
    k = pending_profile_changes(db, scope)
    if k:
        out.append(
            f"\nProfile: {k} proposed change{'s' if k != 1 else ''} to how Shelly writes for you, "
            "learned from your sent mail and corrections. Each follows as a card; nothing changes "
            "until you tap Approve."
        )
        n += k

    # task 0087 (A6): what I learned (design 6.6)
    lines, k = learned_lines(learned(db, scope, now, since))
    out += lines
    n += k

    # rejected proposals: the injection alarm (PA 5.3)
    rej = rejected(db, scope, since)
    if rej:
        out.append(f"\nRejected proposals ({len(rej)}), nothing was done for these:")
        out += [_rejected_line(i) for i in rej[:MAX_LINES]]
        n += len(rej)
    return "\n".join(out), n


# ---- task 0087 (A6): "what I learned" (design 6.6) ---------------------------------------------------

LEARN_LINES = 10  # per list; the rest: /memory pending, /memory


def _q(db, sql: str, args: tuple) -> list:
    try:
        return db.query(sql, args)
    except sqlite3.OperationalError:  # a schema before the awareness migrations
        return []


def learned(db, scope: str, now: datetime, since: datetime) -> dict:
    """The review's learning part, gathered by code. {} when the scope has no person."""
    from agent_harbor.awareness import consolidate as CO
    from agent_harbor.awareness import memory as MEM
    from agent_harbor.awareness import settings as S

    person = S.person_for(db, scope)
    if not person:
        return {}
    s_iso = iso(since)
    try:
        pending = sorted(
            MEM.list_items(db, person, scope, status="pending", limit=200), key=lambda d: d["memory_id"]
        )
        where, args = MEM._visible(person, scope)
        new = [
            MEM.as_dict(r)
            for r in db.query(
                f"SELECT * FROM memory_item WHERE {where} AND status='active'"
                " AND trust IN ('inferred','observed') AND created_at > ? ORDER BY memory_id",
                (*args, s_iso),
            )
        ]
        proposals = CO.open_proposals(db, person, scope, limit=5)
    except sqlite3.OperationalError:
        pending, new, proposals = [], [], []
    instr = _q(
        db,
        "SELECT instruction_id, text, status, approved_at, removed_at FROM instruction WHERE person=?"
        " AND scope=? AND ((status='active' AND approved_at > ?)"
        " OR (removed_at IS NOT NULL AND removed_at > ?))"
        " ORDER BY instruction_id",
        (person, scope, s_iso, s_iso),
    )
    sets = _q(
        db,
        "SELECT change_id, key, new_value, status FROM setting_change WHERE person=? AND scope=?"
        " AND status IN ('applied','undone') AND decided_at > ? ORDER BY change_id",
        (person, scope, s_iso),
    )
    trackers = _q(
        db,
        "SELECT tracker_id, title, kind, last_refreshed_at FROM tracker WHERE person=? AND scope=?"
        " AND status='active' ORDER BY tracker_id",
        (person, scope),
    )
    att = _q(
        db,
        "SELECT SUM(CASE WHEN decision='push' AND state='sent' THEN 1 ELSE 0 END) AS pushed,"
        " SUM(CASE WHEN feedback='useful' THEN 1 ELSE 0 END) AS useful,"
        " SUM(CASE WHEN feedback='not_for_me' THEN 1 ELSE 0 END) AS nfm,"
        " SUM(CASE WHEN feedback='wrong' THEN 1 ELSE 0 END) AS wrong"
        " FROM signal WHERE person=? AND scope=? AND created_at > ? AND category NOT LIKE 'summary:%'",
        (person, scope, s_iso),
    )
    moved = _q(
        db,
        "SELECT category, level_shift FROM attention_weight WHERE person=? AND scope=? AND updated_at > ?"
        " AND level_shift <> 0 ORDER BY category",
        (person, scope, s_iso),
    )
    return {
        "person": person,
        "scope": scope,
        "pending": pending,
        "new": new,
        "proposals": proposals,
        "instructions": [dict(r) for r in instr],
        "settings": [dict(r) for r in sets],
        "trackers": [dict(r) for r in trackers],
        "attention": dict(att[0]) if att else {},
        "moved": [dict(r) for r in moved],
    }


def _mem(d: dict) -> str:
    return f"{d['memory_id']}. {d['subject']}: {d['text']}"


def learned_lines(L: dict) -> tuple[list[str], int]:
    """(lines, number of items) of the learning part."""
    if not L:
        return [], 0
    out, n = [], 0
    pend, new, props = L["pending"], L["new"], L["proposals"]
    if pend or new or props:
        out.append("\nWhat I learned this week:")
    if pend:
        out.append(
            f"Waiting for you ({len(pend)}; Accept = I use it, Reject = I forget it; unanswered ones go"
            " after 30 days):"
        )
        out += [f"- {_mem(d)}" for d in pend[:LEARN_LINES]]
        if len(pend) > LEARN_LINES:
            out.append(f"- ... {len(pend) - LEARN_LINES} more: /memory pending")
        n += len(pend)
    if new:
        out.append(f"Learned from our conversations ({len(new)}, in use; tap Wrong to forget one):")
        out += [f"- {_mem(d)} (learned)" for d in new[:LEARN_LINES]]
        if len(new) > LEARN_LINES:
            out.append(f"- ... {len(new) - LEARN_LINES} more: /memory")
        n += len(new)
    if props:
        out.append("Things you told me that may be out of date (Yes = still true, No = forget it):")
        out += [f"- {p['item']['memory_id']}. {p['question']}" for p in props]
        n += len(props)
    if L["instructions"] or L["settings"]:
        out.append("\nChanged this week (each confirmation had its [Undo]):")
        for r in L["instructions"][:MAX_LINES]:
            verb = "removed" if r["removed_at"] else "new"
            out.append(f"- instruction {r['instruction_id']} {verb}: {str(r['text'])[:100]}")
        for r in L["settings"][:MAX_LINES]:
            verb = "undone" if r["status"] == "undone" else "set to"
            out.append(f"- setting {r['key']} {verb} {str(r['new_value'])[:60]}")
        n += len(L["instructions"]) + len(L["settings"])
    if L["trackers"]:
        out.append("\nTrackers:")
        for t in L["trackers"][:MAX_LINES]:
            last = f", refreshed {str(t['last_refreshed_at'])[:10]}" if t["last_refreshed_at"] else ""
            out.append(f"- {t['tracker_id']}. {str(t['title'])[:80]} ({t['kind']}{last})")
    a = L["attention"] or {}
    if any(a.get(k) for k in ("pushed", "useful", "nfm", "wrong")) or L["moved"]:
        line = (
            f"\nAttention: pushed {int(a.get('pushed') or 0)}, useful {int(a.get('useful') or 0)},"
            f" not for me {int(a.get('nfm') or 0)}"
        )
        if a.get("wrong"):
            line += f", wrong {int(a['wrong'])}"
        if L["moved"]:
            line += "; " + ", ".join(
                f"{m['category']} {'promoted' if m['level_shift'] > 0 else 'demoted'}" for m in L["moved"][:6]
            )
        out.append(line + ".")
        n += 1
    return out, n


def review_items(db, scope: str, now: datetime, since: datetime | None = None) -> dict:
    """The items the review's buttons act on (the gateway builds them with the /memory hashes):
    {"person", "scope", "pending": [...], "new": [...], "proposals": [item dicts]}."""
    L = learned(db, scope, now, since or (now - timedelta(days=7)))
    if not L:
        return {}
    return {
        "person": L["person"],
        "scope": L["scope"],
        "pending": L["pending"][:LEARN_LINES],
        "new": L["new"][:LEARN_LINES],
        "proposals": [p["item"] for p in L["proposals"]],
    }


def profile_person(scope: str) -> str:
    """'personal:owner' -> 'owner' (the profile's person for this review's scope)."""
    from agent_harbor.engine.budget import owner_of

    return owner_of(scope)


def pending_profile_changes(db, scope: str) -> int:
    try:
        r = db.one(
            "SELECT COUNT(*) AS n FROM profile_proposal WHERE person=? AND status='pending'",
            (profile_person(scope),),
        )
    except sqlite3.OperationalError:  # schema before migration 0026
        return 0
    return int(r["n"]) if r else 0


def last_review_at(db, scope: str) -> datetime | None:
    r = db.one("SELECT sent_at FROM engine_review WHERE scope=? ORDER BY sent_at DESC LIMIT 1", (scope,))
    return parse_iso(r["sent_at"]) if r else None
