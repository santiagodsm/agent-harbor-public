"""Learning after conversations (the design notes b, 2.6, decisions 1 and 2; task 0087
A6). Coordinator side: plain code, no model (CLAUDE.md Rule 1). The model step runs in the worker
(worker/engine_learn.py), restricted (no tools, --json-schema), Opus by policy (models "learn").

Hooks (awareness/hooks.py):
    learn_tick(co, now)           every 60 s, switch `learn`: queue the learn steps that are due
    consolidate_nightly(co, now)  daily 03:30 local, switch `consolidate` (awareness/consolidate.py)
    expire_hourly(co, now)        every 3600 s, no switch (code-only expiry, like memory_prune):
                                  pending facts and review proposals unanswered for 30 days expire

When a step is due (learn_tick):
- the conversation is in his own private chat (chat id = his Telegram user, from the profile),
- nothing was said in it for 30 minutes (IDLE_S), counting every message, his and the agents',
- it has at least 3 of his messages (MIN_HIS) since the last learn step on it, within the last
  24 hours; smaller conversations are skipped (and looked at again when they grow),
- no daily step count and no engine budget gate (task 0143b: no caps on agent work).
The step is an `awareness_preview` task (kind `learn`, deliver "telegram" = owner step) whose args
fix the message window (`after` < id <= `upto`); the window is the cursor, so a conversation is
never learned twice and a preview never moves it.

Lease time (`preview_lease_data`, inside lease_next's transaction): code gathers his messages (T1),
the agents' replies (fenced by the worker, no ids) and the memory lines already known (so the model
proposes updates instead of duplicates; `sensitive` items are left out of this restricted step).

Completion (`preview_delivered` -> intake): each candidate's `evidence_message_id` must be one of
HIS messages in that window, re-read from the database; anything else (an agent reply, a message of
another conversation, an invented id) drops the candidate. Then:
- add: stored `inferred`, active at once (decision 1, marked "(learned)" wherever it is shown),
  confidence <= 0.7, importance <= 1, source_kind `extraction`, source_ref `message:<id>`;
- update / forget of a learned (`inferred`/`observed`) item listed in the lease and unchanged since:
  superseded by the corrected line / expired;
- update / forget of a `stated` or `confirmed` item: only PROPOSED for the weekly review
  (awareness/consolidate.propose), never changed directly.
Nothing is sent to Telegram by learning; the Sunday review (engine/review.py) lists what was learned.

Preview: `agent-harbor awareness preview learn --conversation <id>` runs the same step on the last
messages of that conversation (no idle, size or daily checks) and writes only the preview file:
no memory row, no proposal, no cursor.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.awareness import memory as MEM

log = logging.getLogger("agent_harbor.awareness.learn")

AVAILABLE_OPS: frozenset[str] = frozenset()
ARGS: dict = {}
PREVIEW_KINDS: frozenset[str] = frozenset({"learn"})
SCRUB_RESULT_KINDS: frozenset[str] = frozenset({"learn"})  # finding 9

KIND = "learn"
IDLE_S = 30 * 60  # design 2.3 b: idle 30 min
MIN_HIS = 3  # fewer of his messages: skipped
LOOKBACK_H = 24
MAX_MESSAGES = 40
MAX_MSG_CHARS = 1500
MAX_TOTAL_CHARS = 24_000
MAX_MEMORY_LINES = 60
MAX_CANDIDATES = 8
LEARNED_CONFIDENCE = 0.7  # design 2.2: inferred <= 0.7
PENDING_DAYS = 30  # design 6.6: unanswered pending facts expire
TERMINAL = ("completed", "failed", "cancelled")


def sha12(text) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]


def _iso(d: datetime) -> str:
    from agent_harbor.db.repository import iso

    return iso(d)


def _owner(co) -> tuple[str, str, int] | None:
    """(person, scope, telegram user): resolved once from the profile (memory_backfill's rule)."""
    from agent_harbor.awareness import memory_backfill as MB

    return MB._owner(co)


def _tz(c, person: str, scope: str, cfg=None) -> str:
    from agent_harbor.awareness import attention as A

    return A.tz_for(c, person, scope, cfg)


def _uid(c, person: str) -> int | None:
    from agent_harbor.awareness import _db

    r = _db.rows(c, "SELECT telegram_user_id FROM profile_person WHERE person=?", (person,))
    return int(r[0]["telegram_user_id"]) if r and r[0]["telegram_user_id"] is not None else None


def is_his(row, forwarded: frozenset[int] | set[int] = frozenset()) -> bool:
    """One of HIS messages: inbound, written by the user, not a command or a file line, and not a
    message he forwarded (someone else's words: review round 1, finding 7)."""
    t = str(row["text"] or "").lstrip()
    if row["direction"] != "in" or row["author"] != "user" or t.startswith(("/", "[file]")):
        return False
    keys = row.keys() if hasattr(row, "keys") else ()
    tg = row["telegram_message_id"] if "telegram_message_id" in keys else None
    return tg is None or int(tg) not in forwarded


_FORWARD_PATHS = (
    "$.message.forward_origin",
    "$.message.forward_from",
    "$.message.forward_from_chat",
    "$.message.forward_sender_name",
    "$.message.forward_date",
)


def forwarded_ids(c, chat_id: int) -> set[int]:
    """Telegram message ids of the messages he FORWARDED into this chat, read from the raw updates
    the gateway keeps (telegram_update.payload: Bot API forward_origin, or a legacy forward
    field). Their words are someone else's: never evidence for learning."""
    from agent_harbor.awareness import _db

    cond = " OR ".join(f"json_extract(payload, '{p}') IS NOT NULL" for p in _FORWARD_PATHS)
    return {
        int(r["mid"])
        for r in _db.rows(
            c,
            "SELECT json_extract(payload, '$.message.message_id') AS mid FROM telegram_update"
            f" WHERE chat_id=? AND kind='message' AND json_valid(payload) AND ({cond})",
            (int(chat_id),),
        )
        if r["mid"] is not None
    }


# ---- the steps on record ----------------------------------------------------------------------------


def steps(db, kind: str, person: str, scope: str, since: str | None = None) -> list[tuple]:
    """(task row, spec) of the owner steps of `kind` for (person, scope), oldest first."""
    from agent_harbor.awareness import preview as PV

    sql = "SELECT * FROM task WHERE capability_class=? AND prompt LIKE ?"
    args: list = [PV.PREVIEW_CLASS, f'%"{PV.SPEC_KEY}": "{kind}"%']
    if since:
        sql += " AND created_at >= ?"
        args.append(since)
    out = []
    for t in db.query(sql + " ORDER BY task_id", tuple(args)):
        spec = PV.spec_of(t)
        if not spec or spec.get(PV.SPEC_KEY) != kind or spec.get("deliver") != PV.DELIVER_OWNER:
            continue
        if spec["person"] != person or spec["scope"] != scope:
            continue
        out.append((t, spec))
    return out


def runs_today(db, person: str, scope: str, now: datetime, tz: str) -> int:
    """Learn steps queued in this local day (owner steps and previews: both are Opus runs)."""
    from agent_harbor.awareness import preview as PV

    loc = now.astimezone(ZoneInfo(tz))
    midnight = datetime.combine(loc.date(), time(0)).replace(tzinfo=ZoneInfo(tz))
    n = 0
    for t in db.query(
        "SELECT * FROM task WHERE capability_class=? AND prompt LIKE ? AND created_at >= ?",
        (PV.PREVIEW_CLASS, f'%"{PV.SPEC_KEY}": "{KIND}"%', _iso(midnight)),
    ):
        spec = PV.spec_of(t)
        if spec and spec.get(PV.SPEC_KEY) == KIND and spec["person"] == person:
            n += 1
    return n


def _int(v, default: int = 0) -> int:
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return default


def cursors(db, person: str, scope: str, since: str) -> dict[int, int]:
    """conversation id -> the last message id already covered by a learn step."""
    out: dict[int, int] = {}
    for _t, spec in steps(db, KIND, person, scope, since):
        a = spec.get("args") or {}
        cid = _int(a.get("conversation"), -1)
        out[cid] = max(out.get(cid, 0), _int(a.get("upto")))
    return out


# ---- the hook ---------------------------------------------------------------------------------------


def due(db, person: str, scope: str, uid: int, now: datetime) -> list[tuple[int, int, int]]:
    """(conversation, after, upto) of every conversation ready to learn from, oldest first."""
    look = _iso(now - timedelta(hours=LOOKBACK_H))
    idle = _iso(now - timedelta(seconds=IDLE_S))
    done = cursors(db, person, scope, _iso(now - timedelta(hours=LOOKBACK_H + 24)))
    out = []
    for r in db.query(
        "SELECT m.conversation_id AS cid, MAX(m.created_at) AS last_at, MAX(m.message_id) AS upto"
        " FROM message m JOIN conversation c ON c.conversation_id = m.conversation_id"
        " WHERE c.chat_id=? AND m.created_at >= ? GROUP BY m.conversation_id ORDER BY last_at",
        (int(uid), look),
    ):
        cid, upto = int(r["cid"]), int(r["upto"])
        after = done.get(cid, 0)
        if upto <= after:
            continue
        last = db.one(
            "SELECT MAX(created_at) AS t FROM message WHERE conversation_id=? AND message_id > ?",
            (cid, after),
        )
        if last is None or last["t"] is None or last["t"] > idle:
            continue  # still talking (any message in the last 30 min)
        fwd = forwarded_ids(db, uid)
        his = [
            m
            for m in db.query(
                "SELECT direction, author, text, telegram_message_id FROM message WHERE conversation_id=?"
                " AND message_id > ? AND message_id <= ? AND created_at >= ?",
                (cid, after, upto, look),
            )
            if is_his(m, fwd)
        ]
        if len(his) < MIN_HIS:
            continue  # small conversation: skipped (design 2.3 b)
        out.append((cid, after, upto))
    return out


def learn_tick(co, now) -> int:
    """Hook: queue the learn steps that are due. Returns how many were queued. Plain code."""
    db = co.db
    owner = _owner(co)
    if owner is None:
        return 0
    person, scope, uid = owner
    n = 0
    for cid, after, upto in due(db, person, scope, uid, now):
        enqueue(co, person, scope, cid, after, upto)
        n += 1
    return n


def enqueue(co, person: str, scope: str, conversation: int, after: int, upto: int) -> int:
    """The worker step: the preview task class, deliver "telegram" (= this module takes the result)."""
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.act import DEFAULT_CALLER
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    db = co.db
    spec = {
        PV.SPEC_KEY: KIND,
        "args": {"conversation": str(conversation), "after": str(after), "upto": str(upto)},
        "deliver": PV.DELIVER_OWNER,
        "person": person,
        "scope": scope,
        "caller": DEFAULT_CALLER,
    }
    chat = _uid(db, person) or int(co.cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    db.audit(
        "coordinator",
        "awareness.learn",
        "queued",
        entity=f"task:{tid}",
        metadata={"conversation": conversation, "after": after, "upto": upto},
    )
    return tid


def consolidate_nightly(co, now) -> None:
    """Hook: nightly 03:30 consolidation (awareness/consolidate.py)."""
    from agent_harbor.awareness import consolidate as CO

    CO.nightly(co, now)


def expire_hourly(co, now) -> int:
    """Hook (no switch, code only): pending facts and open proposals unanswered for 30 days."""
    from agent_harbor.awareness import consolidate as CO

    try:
        return expire_pending(co.db, now) + CO.expire_proposals(co.db, now)
    except Exception:  # noqa: BLE001 - maintenance must go on
        log.exception("learn expiry failed")
        return 0


def expire_pending(db, now: datetime) -> int:
    """Design 6.6: a pending item (facts from others' mail or web, backfill candidates) he never
    answered expires after 30 days. Kept as history (status expired), never shown again."""
    cut = MEM._iso(now - timedelta(days=PENDING_DAYS))
    now_s = MEM._iso(now)
    n = 0

    def fn(cx):
        nonlocal n
        for r in cx.execute(
            "SELECT * FROM memory_item WHERE status='pending' AND created_at < ?", (cut,)
        ).fetchall():
            cx.execute(
                "UPDATE memory_item SET status='expired', updated_at=?"
                " WHERE memory_id=? AND status='pending'",
                (now_s, r["memory_id"]),
            )
            MEM._event(
                cx,
                now_s,
                r,
                "expire",
                r["text"],
                r["text"],
                "maintenance",
                "learn",
                f"pending {PENDING_DAYS} days without an answer",
            )
            n += 1

    with db.tx() as cx:
        fn(cx)
    return n


# ---- lease time: what the worker gets ---------------------------------------------------------------


def gather(c, person: str, scope: str, conversation: int, after: int, upto: int | None) -> dict:
    """The step's input, by code. `upto` None (a preview): the last messages of the conversation."""
    from agent_harbor.awareness import _db

    uid = _uid(c, person)
    conv = _db.rows(c, "SELECT chat_id FROM conversation WHERE conversation_id=?", (int(conversation),))
    if uid is None or not conv or int(conv[0]["chat_id"]) != uid:
        return {"skip": "not a conversation in his private chat"}
    sql = (
        "SELECT message_id, direction, author, text, telegram_message_id FROM message"
        " WHERE conversation_id=? AND message_id > ?"
    )
    args: list = [int(conversation), int(after)]
    fwd = forwarded_ids(c, uid)
    if upto is not None:
        sql += " AND message_id <= ?"
        args.append(int(upto))
    rows = list(reversed(_db.rows(c, sql + " ORDER BY message_id DESC LIMIT ?", (*args, MAX_MESSAGES))))
    msgs, his_ids, total = [], [], 0
    for r in rows:
        text = str(r["text"] or "")[:MAX_MSG_CHARS]
        if is_his(r, fwd):
            msgs.append({"id": int(r["message_id"]), "who": "him", "text": text})
            his_ids.append(int(r["message_id"]))
        elif r["direction"] == "out":
            msgs.append({"who": "agent", "text": text})  # fenced by the worker, no id
        else:
            continue
        total += len(text)
    while total > MAX_TOTAL_CHARS and msgs:  # keep the newest
        total -= len(msgs.pop(0)["text"])
    known: dict[int, dict] = {}
    for d in MEM.list_items(c, person, scope, limit=MAX_MEMORY_LINES // 2, order="used"):
        known[int(d["memory_id"])] = d
    for m in [m for m in msgs if m["who"] == "him"][-10:]:
        for d in MEM.search(c, person, scope, m["text"], limit=5):
            known.setdefault(int(d["memory_id"]), d)
    mem = [
        {
            "id": int(d["memory_id"]),
            "kind": d["kind"],
            "subject": d["subject"],
            "text": d["text"],
            "trust": d["trust"],
            "created_at": d["created_at"],
        }
        for d in list(known.values())[:MAX_MEMORY_LINES]
        if d.get("sensitivity") != "sensitive"  # a restricted engine step: no sensitive items
    ]
    return {
        "messages": msgs,
        "memory": mem,
        "seen": {str(d["id"]): sha12(d["text"]) for d in mem},
        "window": {
            "conversation": int(conversation),
            "after": int(after),
            "upto": int(upto) if upto is not None else (int(rows[-1]["message_id"]) if rows else int(after)),
            "his": his_ids,
        },
    }


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    from agent_harbor.awareness import preview as PV
    from agent_harbor.awareness import switches as SW

    a = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    cid = _int(a.get("conversation"), -1)
    if cid < 0:
        return {"skip": "say --conversation <id>"}
    if spec.get("deliver") == PV.DELIVER_OWNER:
        if not SW.enabled("learn"):
            return {"skip": "learn is switched off"}
        return gather(c, spec["person"], spec["scope"], cid, _int(a.get("after")), _int(a.get("upto")))
    return gather(c, spec["person"], spec["scope"], cid, 0, None)


def preview_run(cfg, eng: dict, tick) -> dict:
    """Worker side (called only by worker/preview_runner.py)."""
    import importlib

    return importlib.import_module("agent_harbor.worker.engine_learn").run(cfg, eng, tick)


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    """Completion of a real learn step (coordinator): check and store the candidates."""
    from agent_harbor.awareness import switches as SW

    if not ok:
        log.info("learn step %s failed; nothing stored", info.get("task_id"))
        return
    if not SW.enabled("learn"):
        co.db.audit(
            "coordinator",
            "awareness.learn",
            "skipped",
            entity=f"task:{info.get('task_id')}",
            metadata={"why": "switched off"},
        )
        return
    try:
        body = json.loads(str(rep.get("text") or "{}"))
    except ValueError:
        body = {}
    intake(co.db, spec, int(info["task_id"]), body if isinstance(body, dict) else {})


# ---- completion: the checks -------------------------------------------------------------------------


def his_window(db, person: str, scope: str, conversation: int, after: int, upto: int) -> set[int]:
    """HIS message ids in the step's window, re-read from the database (never from the report)."""
    uid = _uid(db, person)
    conv = db.one("SELECT chat_id FROM conversation WHERE conversation_id=?", (int(conversation),))
    if uid is None or conv is None or int(conv["chat_id"]) != uid:
        return set()
    fwd = forwarded_ids(db, uid)
    return {
        int(r["message_id"])
        for r in db.query(
            "SELECT message_id, direction, author, text, telegram_message_id FROM message"
            " WHERE conversation_id=? AND message_id > ? AND message_id <= ?",
            (int(conversation), int(after), int(upto)),
        )
        if is_his(r, fwd)
    }


def intake(db, spec: dict, task_id: int, body: dict) -> dict:
    """Validate and apply a finished step's candidates. Returns counts (tests, audit)."""
    from agent_harbor.awareness import consolidate as CO

    person, scope = spec["person"], spec["scope"]
    a = spec.get("args") or {}
    cid, after, upto = _int(a.get("conversation"), -1), _int(a.get("after")), _int(a.get("upto"))
    allowed = his_window(db, person, scope, cid, after, upto)
    seen = body.get("seen") if isinstance(body.get("seen"), dict) else {}
    counts = {"added": 0, "updated": 0, "expired": 0, "proposed": 0, "dropped": 0}
    why: list[str] = []
    actor = f"learn:task:{task_id}"
    for x in (body.get("candidates") or [])[:MAX_CANDIDATES]:
        reason = _apply(db, person, scope, x, allowed, seen, actor, counts, CO)
        if reason:
            counts["dropped"] += 1
            why.append(reason)
    db.audit(
        "coordinator",
        "awareness.learn",
        "ok",
        entity=f"task:{task_id}",
        metadata={**counts, "dropped_why": why[:8], "offered": len(body.get("candidates") or [])},
    )
    return counts


def _apply(db, person, scope, x, allowed: set[int], seen: dict, actor: str, counts: dict, CO) -> str | None:
    """One candidate. Returns the drop reason, or None when it was used."""
    if not isinstance(x, dict):
        return "not an object"
    ev = x.get("evidence_message_id")
    if not isinstance(ev, int) or isinstance(ev, bool) or ev not in allowed:
        return "evidence is not one of his messages"  # an agent reply, another chat, made up
    op = x.get("op")
    if op == "add":
        imp = x.get("importance") if isinstance(x.get("importance"), int) else 1
        sens = x.get("sensitivity") if x.get("sensitivity") in MEM.SENSITIVITY else "normal"
        before = _max_id(db)
        try:
            mid = MEM.add(
                db,
                person,
                scope,
                kind=str(x.get("kind")),
                subject=str(x.get("subject") or ""),
                text=str(x.get("text") or ""),
                trust="inferred",
                source_kind="extraction",
                source_ref=f"message:{ev}",
                created_by=actor,
                importance=min(1, max(0, imp)),
                sensitivity=sens,
                expires_at=x.get("expires_at") or None,
                status="active",  # decision 1: active at once, "(learned)"
                confidence=LEARNED_CONFIDENCE,
            )
        except MEM.MemoryError as e:
            return f"refused: {str(e)[:80]}"
        if mid <= before:
            return "already known"
        counts["added"] += 1
        return None
    if op not in ("update", "forget"):
        return "unknown op"
    mid = x.get("memory_id")
    if not isinstance(mid, int) or str(mid) not in seen:
        return "memory_id not among the lines it was shown"
    r = MEM._row(db, person, scope, mid)
    if r is None or r["status"] != "active" or sha12(r["text"]) != seen[str(mid)]:
        return "the memory line changed or is gone"
    if r["trust"] in CO.PROTECTED:
        pid = CO.propose(
            db,
            person,
            scope,
            r,
            op=op,
            origin="learn",
            caller=actor,
            other=str(x.get("text") or "")[:300] if op == "update" else "",
            reason=f"message:{ev}",
        )
        if pid is None:
            return "proposal not stored"
        counts["proposed"] += 1
        return None
    if op == "update":
        try:
            MEM.update(
                db,
                person,
                scope,
                mid,
                actor=actor,
                origin="learn",
                text=str(x.get("text") or ""),
                reason=f"message:{ev}",
                trust="inferred",
            )
        except MEM.MemoryError as e:
            return f"refused: {str(e)[:80]}"
        counts["updated"] += 1
        return None
    CO.expire_item(db, r, actor, f"message:{ev}")
    counts["expired"] += 1
    return None


def _max_id(db) -> int:
    r = db.one("SELECT COALESCE(MAX(memory_id), 0) AS n FROM memory_item")
    return int(r["n"]) if r else 0
