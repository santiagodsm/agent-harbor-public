"""Memory backfill, once (the design notes e; task 0078 A1; handoff 2026-10-28
sections 17 and 18). Coordinator side: plain code, no model (CLAUDE.md Rule 1).

`tick(co, now)` runs every 60 s from the awareness hooks while the `memory_backfill` switch is on:

1. Profile lines: his profile's `identity` and `preferences` lines are copied by code as `stated`,
   importance 2, active (his own written words).
2. Candidates: one engine step per source, at most once ever (`calendar`: routines and places from
   12 months of his own calendars; `sent_mail`: his top personal Sent-mail correspondents). Each is
   an `awareness_preview` task with args {"source", "apply": "1"}; the worker runs ONE restricted
   Sonnet session for it (worker/memory_backfill_worker.py: no tools, --json-schema) and reports
   candidate lines only. The engine budget counts the run (preview.on_complete).
3. Intake: a finished step's candidates are validated (memory.add_fact: profile line rules, kinds
   allowed per source) and stored `pending` (calendar `observed`, Sent mail `inferred`), never
   active and never an instruction: the text came partly from others (invites, greetings).
4. The card: "I think I know N things about you. [Accept all] [Review one by one] [Discard]",
   posted once to his private chat, only at or after 07:40 local and never in quiet hours (it
   waits for the morning). Accept all = `confirmed`; Discard = the learned ones are rejected
   (blanked); Review = the pending list with [Accept] [Reject] per line (/memory pending).

The card's buttons `mem:b:<a|o|d>:<hash>` bind to the person and the exact set of pending backfill
items (a changed set refuses the tap); only that person's Telegram user, in his private chat.

State lives in existing tables only: memory_item (source_ref 'backfill:<task>'), task rows, the
card's outbound_message (kind 'memory:backfill') and audit_event markers.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from agent_harbor.awareness import memory as MEM

log = logging.getLogger("agent_harbor.awareness.memory_backfill")

SOURCES = ("calendar", "sent_mail")
KINDS_BY_SOURCE = {"calendar": ("routine", "place"), "sent_mail": ("person",)}
TRUST_BY_SOURCE = {"calendar": "observed", "sent_mail": "inferred"}
MAX_PER_SOURCE = 40
CARD_AT = "07:40"
CARD_KIND = "memory:backfill"
CB = "mem:b:"
MARK_PROFILE = "memory.backfill.profile"
MARK_STORED = "memory.backfill.stored"
MARK_CARD = "memory.backfill.card"
TERMINAL = ("completed", "failed", "cancelled")
CARD_LINES = 25


def _owner(co) -> tuple[str, str, int] | None:
    """(person, scope, telegram user) of the owner: resolved once from his Telegram user and checked
    with profile.person_of_scope. None: no profile yet (nothing to do)."""
    from agent_harbor import profile as PF

    try:
        uid = int(co.cfg.authorized_user_id)
    except (TypeError, ValueError, AttributeError):
        return None
    person = PF.ProfileStore(co.db).person_for_user(uid)
    if not person:
        return None
    scope = f"personal:{person}"
    with co.db.tx() as c:
        if PF.person_of_scope(c, scope) != person:
            return None
    return person, scope, uid


def _marked(db, op: str, entity: str) -> bool:
    return (
        db.one("SELECT 1 FROM audit_event WHERE operation=? AND entity=? LIMIT 1", (op, entity)) is not None
    )


def copy_profile(db, person: str, scope: str) -> int:
    """Design 2.3 e: identity and preferences lines, copied by code as `stated`, importance 2."""
    from agent_harbor import profile as PF

    vid, content = PF.ProfileStore(db).content(person)
    if vid is None:
        return 0
    n = 0
    for section, kind in (("identity", "fact"), ("preferences", "preference")):
        for ln in content.get(section) or []:
            mid = MEM.add_fact(
                db,
                person,
                scope,
                kind,
                person.capitalize(),
                ln,
                "stated",
                "profile",
                f"profile:v{vid}:{section}",
                importance=2,
                created_by="profile",
            )
            n += mid is not None
    return n


def _tasks(db, person: str, scope: str) -> dict[str, object]:
    """source -> the backfill task row (the first one; there is at most one per source)."""
    from agent_harbor.awareness import preview as PV

    out: dict[str, object] = {}
    for t in db.query(
        "SELECT * FROM task WHERE capability_class=? AND prompt LIKE ? ORDER BY task_id",
        (PV.PREVIEW_CLASS, '%"memory_backfill"%'),
    ):
        spec = PV.spec_of(t)
        if not spec or spec.get(PV.SPEC_KEY) != "memory_backfill":
            continue
        args = spec.get("args") or {}
        if args.get("apply") != "1" or spec["person"] != person or spec["scope"] != scope:
            continue
        out.setdefault(str(args.get("source")), t)
    return out


def _enqueue(co, person: str, scope: str, source: str) -> int | None:
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.act import DEFAULT_CALLER

    try:
        tid = PV.enqueue(
            co.db,
            co.cfg,
            "memory_backfill",
            {"source": source, "apply": "1"},
            person=person,
            scope=scope,
            caller=DEFAULT_CALLER,
        )
    except (LookupError, ValueError) as e:
        log.warning("memory backfill %s not queued: %s", source, e)
        return None
    co.db.audit("coordinator", "memory.backfill", "queued", entity=f"task:{tid}", metadata={"source": source})
    return tid


def candidates_of(task_row) -> tuple[str | None, list[dict]]:
    """(source, candidates) from a finished backfill step's result (worker report, data only)."""
    try:
        rep = (json.loads(task_row["result"] or "{}") or {}).get("engine") or {}
        body = json.loads(rep.get("text") or "{}")
    except (ValueError, TypeError, AttributeError):
        return None, []
    if not isinstance(body, dict):
        return None, []
    src = body.get("memory_backfill")
    cands = body.get("candidates")
    if src not in SOURCES or not isinstance(cands, list):
        return None, []
    return src, [x for x in cands if isinstance(x, dict)]


def store(db, person: str, scope: str, task_row) -> int:
    """Validate and store a finished step's candidates as pending. Returns how many were new."""
    src, cands = candidates_of(task_row) if task_row["status"] == "completed" else (None, [])
    n = 0
    for x in cands[:MAX_PER_SOURCE] if src else ():
        kind, subject, text = x.get("kind"), x.get("subject"), x.get("text")
        if kind not in KINDS_BY_SOURCE[src] or not isinstance(subject, str) or not isinstance(text, str):
            continue
        mid = MEM.add_fact(
            db,
            person,
            scope,
            kind,
            subject,
            text,
            TRUST_BY_SOURCE[src],
            src,
            f"backfill:{task_row['task_id']}",
            status="pending",  # waits for his tap on the card (Accept all = confirmed)
            importance=1,
            created_by="backfill",
        )
        n += mid is not None
    db.audit(
        "coordinator",
        MARK_STORED,
        "ok",
        entity=f"task:{task_row['task_id']}",
        metadata={"source": src, "stored": n, "offered": len(cands)},
    )
    # review round 1 (finding 9): the candidates now live only as memory items (pending rows a
    # forget blanks); the step's result keeps the source and counts, not the texts
    from agent_harbor.awareness import preview as PV

    PV.scrub_result(db, int(task_row["task_id"]), None, memory_backfill=src, stored=n, offered=len(cands))
    return n


def pending_ids(db, person: str, scope: str) -> list[int]:
    return [
        int(r["memory_id"])
        for r in db.query(
            "SELECT memory_id FROM memory_item WHERE person=? AND scope=? AND status='pending'"
            " AND source_ref LIKE 'backfill:%' ORDER BY memory_id",
            (person, scope),
        )
    ]


def card_hash(person: str, scope: str, ids: list[int]) -> str:
    body = json.dumps([person, scope, sorted(int(i) for i in ids)], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:12]


def card_due(now: datetime, tz: str) -> bool:
    """Handoff section 17: at or after 07:40 local, never in quiet hours."""
    from agent_harbor.engine.matters import quiet_hours

    local = now.astimezone(ZoneInfo(tz)) if tz else now.astimezone()
    return local.strftime("%H:%M") >= CARD_AT and not quiet_hours(now, tz or "UTC")


def card_text(db, person: str, scope: str) -> tuple[str, list[int], int]:
    prof = db.query(
        "SELECT * FROM memory_item WHERE person=? AND scope=? AND status='active' AND source_kind='profile'"
        " ORDER BY memory_id",
        (person, scope),
    )
    ids = pending_ids(db, person, scope)
    pend = [MEM._row(db, person, scope, i) for i in ids]
    n = len(prof) + len(pend)
    lines = [f"I think I know {n} things about you."]
    if prof:
        lines.append(f"\nFrom your profile ({len(prof)}, already in use):")
        lines += [f"- {r['text']}" for r in prof[:8]]
        if len(prof) > 8:
            lines.append(f"- and {len(prof) - 8} more")
    if pend:
        lines.append(f"\nLearned from your calendar and Sent mail ({len(pend)}, waiting for you):")
        shown = pend[: max(0, CARD_LINES - min(len(prof), 8))]
        lines += [f"- {r['subject']}: {r['text']}" for r in shown if r is not None]
        if len(pend) > len(shown):
            lines.append(f"- and {len(pend) - len(shown)} more (Review one by one shows all)")
        lines.append(
            "\nAccept all: I use them. Discard: I forget the learned ones. /memory shows everything."
        )
    return "\n".join(lines), ids, n


def card_markup(person: str, scope: str, ids: list[int]) -> dict | None:
    if not ids:
        return None
    h = card_hash(person, scope, ids)
    return {
        "inline_keyboard": [
            [
                {"text": "Accept all", "callback_data": f"{CB}a:{h}"},
                {"text": "Review one by one", "callback_data": f"{CB}o:{h}"},
            ],
            [{"text": "Discard", "callback_data": f"{CB}d:{h}"}],
        ]
    }


def post_card(co, person: str, scope: str, uid: int) -> int | None:
    from agent_harbor.agents import pilot_says
    from agent_harbor.engine.email_path import MINI

    text, ids, n = card_text(co.db, person, scope)
    if n == 0:
        co.db.audit("coordinator", MARK_CARD, "empty", entity=f"person:{person}")
        return None
    with co.db.tx():
        conv = co.db.conversation_for(uid, None, None, "General", MINI)
        oid = co.db.enqueue_outbound(
            uid,
            None,
            pilot_says(text),
            int(conv["conversation_id"]),
            None,
            CARD_KIND,
            reply_markup=card_markup(person, scope, ids),
        )
        co.db.audit("coordinator", MARK_CARD, "posted", entity=f"person:{person}", metadata={"items": n})
    return oid


def tick(co, now: datetime) -> int:
    """One pass (see the module doc). Returns how many things it did. Never raises."""
    try:
        return _tick(co, now)
    except Exception:  # noqa: BLE001 - maintenance must go on
        log.exception("memory backfill tick failed")
        return 0


def _tick(co, now: datetime) -> int:
    from agent_harbor.engine import jobs as J

    who = _owner(co)
    if who is None:
        return 0
    person, scope, uid = who
    db = co.db
    did = 0
    ent = f"person:{person}"
    if _marked(db, MARK_CARD, ent):
        return 0  # done: the backfill is one time
    if not _marked(db, MARK_PROFILE, ent):
        n = copy_profile(db, person, scope)
        db.audit("coordinator", MARK_PROFILE, "ok", entity=ent, metadata={"copied": n})
        did += 1
    tasks = _tasks(db, person, scope)
    for src in SOURCES:
        if src not in tasks and _enqueue(co, person, scope, src) is not None:
            did += 1
    if len(tasks) < len(SOURCES):
        return did  # just queued: the next ticks look at the results
    for t in tasks.values():
        if t["status"] in TERMINAL and not _marked(db, MARK_STORED, f"task:{t['task_id']}"):
            store(db, person, scope, t)
            did += 1
    if all(t["status"] in TERMINAL for t in tasks.values()) and card_due(now, J.local_tz_name()):
        if post_card(co, person, scope, uid) is not None:
            did += 1
    return did


# ---- the card's buttons (gateway/memory_command.py calls these) --------------------------------------


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(CB)


def decide(db, user_id, chat_id, chat_type, data: str) -> tuple[str, bool, str | None]:
    """One tap on the backfill card: (note, ok, action). Only the person's own Telegram user in his
    private chat, with the hash matching the current set of pending backfill items."""
    from agent_harbor import profile as PF

    actor = f"telegram:{user_id}"
    parts = str(data or "")[len(CB) :].split(":")
    if len(parts) != 2 or parts[0] not in ("a", "o", "d"):
        return "Unknown button.", False, None
    action, h = parts
    person = PF.ProfileStore(db).person_for_user(user_id) if user_id is not None else None
    if person is None or chat_type != "private" or chat_id != user_id:
        db.audit(actor, "memory.backfill.decide", "refused", metadata={"reason": "user not allowed"})
        return "Not allowed.", False, None
    scope = f"personal:{person}"
    ids = pending_ids(db, person, scope)
    if not ids:
        return "Nothing waiting any more.", False, None
    if card_hash(person, scope, ids) != h:
        db.audit(actor, "memory.backfill.decide", "refused", metadata={"reason": "hash mismatch"})
        return "This card changed since it was posted; use /memory pending.", False, None
    if action == "o":
        return f"{len(ids)} waiting; here they are.", True, "review"
    n = 0
    for i in ids:
        if action == "a":
            n += MEM.confirm(db, person, scope, i, actor=actor, origin="command")
        else:
            n += MEM.forget(db, person, scope, i, actor=actor, origin="command", reason="backfill discarded")
    db.audit(actor, "memory.backfill.decide", "ok", metadata={"action": action, "items": n})
    if action == "a":
        return f"Accepted {n} things; I use them from now on.", True, "accepted"
    return f"Discarded {n} learned things.", True, "discarded"
