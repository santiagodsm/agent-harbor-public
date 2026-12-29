"""Nightly memory consolidation and the review's proposals (the design notes part 2, 6.6;
task 0087 A6). Coordinator side: plain code, no model (CLAUDE.md Rule 1); the model step runs in
the worker (worker/engine_learn.py: restricted, no tools, --json-schema, Opus by policy).

`nightly(co, now)` (hook `consolidate`, daily 03:30 local, switch `consolidate`): skipped when fewer
than 10 memory items changed since the last consolidation (memory_event rows of other actors), or
when the engine budget is closed. Otherwise ONE step: kind `consolidate`, deliver "telegram"
(= this module takes the result).

The model returns operations on the active items it was shown: `merge` (duplicates), `supersede`
(old_id contradicted by new_id), `stale` (no longer true by its own words). Code enforces:
- every id was in the lease and its text is unchanged since (hash), the item is still active;
- the trust rule: `stated`/`confirmed` beats `observed`/`inferred`; at the same trust the newer
  wins; a supersede against the rule is dropped;
- `stated` and `confirmed` items (PROTECTED) are never changed here: an operation that would
  change one becomes a PROPOSAL ("Still true: ...? [Yes] [No, forget it]") for the Sunday review.
  Learned items (`inferred`/`observed`) are merged, superseded or expired directly.

Proposals are `engine_action` rows (type `memory_proposal`, decision `ask`, state `proposed`; no
new table). Their answer is the memory item itself: [Yes] = memory_confirm, [No, forget it] =
memory_forget (the /memory buttons, hash-bound, his user only). A proposal is resolved when its item
was confirmed after it, changed or is no longer active; unanswered ones expire after 30 days.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta

from agent_harbor.awareness import memory as MEM

log = logging.getLogger("agent_harbor.awareness.consolidate")

PREVIEW_KINDS: frozenset[str] = frozenset({"consolidate"})
SCRUB_RESULT_KINDS: frozenset[str] = frozenset({"consolidate"})  # finding 9
KIND = "consolidate"
MIN_CHANGES = 10  # design 2.5: skipped when fewer items changed since the last run
MAX_ITEMS = 600  # the active cap (memory.MAX_ACTIVE_PER_PERSON)
PROTECTED = ("stated", "confirmed")
ACTION_TYPE = "memory_proposal"
PROPOSAL_DAYS = 30
ACTOR = "consolidate"


def _rank(trust: str) -> int:
    return 2 if trust in PROTECTED else 1


def _iso(d: datetime) -> str:
    from agent_harbor.db.repository import iso

    return iso(d)


# ---- the hook ---------------------------------------------------------------------------------------


def last_run_at(db, person: str, scope: str) -> str | None:
    from agent_harbor.awareness import learn as L

    s = L.steps(db, KIND, person, scope)
    return s[-1][0]["created_at"] if s else None


def changes_since(db, person: str, since: str | None) -> int:
    """Distinct memory items changed (any memory_event of another actor) since `since`."""
    sql = (
        "SELECT COUNT(DISTINCT memory_id) AS n FROM memory_event WHERE person=?"
        " AND actor NOT LIKE 'consolidate%'"
    )
    args: list = [person]
    if since:
        sql += " AND created_at > ?"
        args.append(since)
    r = db.one(sql, tuple(args))
    return int(r["n"]) if r else 0


def nightly(co, now: datetime) -> int | None:
    """Queue tonight's consolidation step, or skip. Returns the task id or None."""
    from agent_harbor.awareness import learn as L

    db = co.db
    owner = L._owner(co)
    if owner is None:
        return None
    person, scope, _uid = owner
    n = changes_since(db, person, last_run_at(db, person, scope))
    if n < MIN_CHANGES:
        db.audit("coordinator", "awareness.consolidate", "skipped", metadata={"changed": n})
        return None
    return enqueue(co, person, scope, n)


def enqueue(co, person: str, scope: str, changed: int) -> int:
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.act import DEFAULT_CALLER
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    db = co.db
    spec = {
        PV.SPEC_KEY: KIND,
        "args": {"changed": str(int(changed))},
        "deliver": PV.DELIVER_OWNER,
        "person": person,
        "scope": scope,
        "caller": DEFAULT_CALLER,
    }
    from agent_harbor.awareness import learn as L

    chat = L._uid(db, person) or int(co.cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    db.audit(
        "coordinator", "awareness.consolidate", "queued", entity=f"task:{tid}", metadata={"changed": changed}
    )
    return tid


# ---- lease and completion (awareness/preview.py owner contract) -------------------------------------


def gather(c, person: str, scope: str, now: datetime) -> dict:
    from agent_harbor.awareness import learn as L

    items = [
        {
            "id": int(d["memory_id"]),
            "kind": d["kind"],
            "subject": d["subject"],
            "text": d["text"],
            "trust": d["trust"],
            "created_at": d["created_at"],
        }
        for d in MEM.list_items(c, person, scope, limit=200, order="recent")
        + MEM.list_items(c, person, scope, limit=200, order="used")
        if d.get("sensitivity") != "sensitive"
    ]
    uniq = {d["id"]: d for d in items}
    items = list(uniq.values())[:MAX_ITEMS]
    return {
        "items": items,
        "seen": {str(d["id"]): L.sha12(d["text"]) for d in items},
        "today": now.date().isoformat(),
    }


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    from agent_harbor.awareness import preview as PV
    from agent_harbor.awareness import switches as SW

    if spec.get("deliver") == PV.DELIVER_OWNER and not SW.enabled("consolidate"):
        return {"skip": "consolidate is switched off"}
    return gather(c, spec["person"], spec["scope"], now)


def preview_run(cfg, eng: dict, tick) -> dict:
    import importlib

    return importlib.import_module("agent_harbor.worker.engine_learn").run(cfg, eng, tick)


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    from agent_harbor.awareness import switches as SW

    if not ok or not SW.enabled("consolidate"):
        return
    try:
        body = json.loads(str(rep.get("text") or "{}"))
    except ValueError:
        body = {}
    intake(co.db, spec, int(info["task_id"]), body if isinstance(body, dict) else {})


def _live(db, person, scope, mid, seen: dict):
    """The item when it was in the lease, is still active and its text is unchanged; else None."""
    if not isinstance(mid, int) or isinstance(mid, bool) or str(mid) not in seen:
        return None
    from agent_harbor.awareness import learn as L

    r = MEM._row(db, person, scope, mid)
    if r is None or r["status"] != "active" or L.sha12(r["text"]) != seen[str(mid)]:
        return None
    return r


def intake(db, spec: dict, task_id: int, body: dict) -> dict:
    person, scope = spec["person"], spec["scope"]
    seen = body.get("seen") if isinstance(body.get("seen"), dict) else {}
    counts = {"merged": 0, "superseded": 0, "expired": 0, "proposed": 0, "dropped": 0}
    why: list[str] = []
    actor = f"{ACTOR}:task:{task_id}"
    for x in (body.get("ops") or [])[:30]:
        try:
            r = _op(db, person, scope, x if isinstance(x, dict) else {}, seen, actor, counts)
        except MEM.MemoryError as e:
            r = f"refused: {str(e)[:80]}"
        if r:
            counts["dropped"] += 1
            why.append(r)
    db.audit(
        "coordinator",
        "awareness.consolidate",
        "ok",
        entity=f"task:{task_id}",
        metadata={**counts, "dropped_why": why[:10]},
    )
    return counts


def _op(db, person, scope, x: dict, seen: dict, actor: str, counts: dict) -> str | None:
    # review round 1 (finding 9): the model's free-text `reason` is never stored (memory_event
    # and proposals keep ids and codes only, so a forget leaves no copy of the words)
    op = x.get("op")
    if op == "stale":
        r = _live(db, person, scope, x.get("id"), seen)
        if r is None:
            return "unknown or changed item"
        if r["trust"] in PROTECTED:
            return _proposed(db, person, scope, r, "stale", actor, None, counts)
        expire_item(db, r, actor, "stale")
        counts["expired"] += 1
        return None
    if op == "supersede":
        old = _live(db, person, scope, x.get("old_id"), seen)
        new = _live(db, person, scope, x.get("new_id"), seen)
        if old is None or new is None or old["memory_id"] == new["memory_id"]:
            return "unknown or changed item"
        # the rule (design 2.5), enforced by code whatever the model said
        if _rank(new["trust"]) < _rank(old["trust"]):
            return "a learned line cannot replace one he said"
        if _rank(new["trust"]) == _rank(old["trust"]) and new["memory_id"] < old["memory_id"]:
            return "the older line cannot replace the newer one"
        if old["trust"] in PROTECTED:
            return _proposed(db, person, scope, old, "supersede", actor, int(new["memory_id"]), counts)
        supersede_item(db, old, int(new["memory_id"]), actor, "contradicted")
        counts["superseded"] += 1
        return None
    if op == "merge":
        ids = [i for i in (x.get("ids") or []) if isinstance(i, int)]
        rows = [_live(db, person, scope, i, seen) for i in dict.fromkeys(ids)]
        if len(rows) < 2 or any(r is None for r in rows):
            return "unknown or changed item"
        prot = sorted((r for r in rows if r["trust"] in PROTECTED), key=lambda r: r["memory_id"])
        free = [r for r in rows if r["trust"] not in PROTECTED]
        if prot:
            keep = prot[-1]  # the newest line he said stays as it is
            for r in free:
                supersede_item(db, r, int(keep["memory_id"]), actor, "duplicate")
                counts["superseded"] += 1
            for r in prot[:-1]:  # an older duplicate he said: only asked about
                _proposed(db, person, scope, r, "merge", actor, int(keep["memory_id"]), counts)
            return None
        keep = max(free, key=lambda r: int(r["memory_id"]))
        text = x.get("text") if isinstance(x.get("text"), str) and x.get("text").strip() else keep["text"]
        nid = MEM.update(
            db,
            person,
            scope,
            int(keep["memory_id"]),
            actor=actor,
            origin=ACTOR,
            text=text,
            reason="merged",
        )
        for r in free:
            if r["memory_id"] != keep["memory_id"]:
                supersede_item(db, r, nid, actor, "merged")
        counts["merged"] += 1
        return None
    return "unknown op"


def _proposed(db, person, scope, r, op, actor, other_id, counts) -> str | None:
    pid = propose(db, person, scope, r, op=op, origin=ACTOR, caller=actor, other_id=other_id)
    if pid is None:
        return "proposal not stored"
    counts["proposed"] += 1
    return None


# ---- direct changes to learned items ----------------------------------------------------------------


def expire_item(db, r, actor: str, reason: str) -> bool:
    def fn(cx):
        now = db.now()
        cur = cx.execute(
            "UPDATE memory_item SET status='expired', updated_at=? WHERE memory_id=? AND status='active'"
            " AND trust NOT IN ('stated','confirmed')",
            (now, int(r["memory_id"])),
        )
        if cur.rowcount == 1:
            MEM._event(cx, now, r, "expire", r["text"], r["text"], actor, ACTOR, reason)
        return cur.rowcount == 1

    with db.tx() as cx:
        return fn(cx)


def supersede_item(db, r, by_id: int, actor: str, reason: str) -> bool:
    """A learned item replaced by `by_id`. The event reason "by:<id> <code>" is the merge link a
    forget of `by_id` follows (memory._chain_rows; review round 1, finding 2)."""
    with db.tx() as cx:
        now = db.now()
        cur = cx.execute(
            "UPDATE memory_item SET status='superseded', updated_at=? WHERE memory_id=? AND status='active'"
            " AND trust NOT IN ('stated','confirmed')",
            (now, int(r["memory_id"])),
        )
        if cur.rowcount == 1:
            MEM._event(
                cx, now, r, "supersede", r["text"], r["text"], actor, ACTOR,
                f"{MEM.MERGED_INTO}{int(by_id)} {reason}"[:300],
            )
        return cur.rowcount == 1


# ---- proposals --------------------------------------------------------------------------------------


def question(op: str, text: str, other: str) -> str:
    if op == "stale":
        return f"Still true: {text}?"
    if op == "forget":
        return f"Still true: {text}? (you said something that ends it)"
    if other:
        return f"Still true: {text}? A newer note says: {other}"
    return f"Still true: {text}?"


def propose(
    db,
    person,
    scope,
    r,
    *,
    op: str,
    origin: str,
    caller: str,
    other: str = "",
    other_id: int | None = None,
    reason: str = "",
) -> int | None:
    """One open question about a `stated`/`confirmed` item for the weekly review. Idempotent per
    (item, its text, op). Returns the engine_action id, or None. The newer line is named by its
    memory id (`other_id`) when it is an item; `other` (a learned correction that is no item yet)
    is blanked by memory.forget. `reason` is an id or code, never model text (finding 9)."""
    from agent_harbor.awareness import learn as L
    from agent_harbor.engine import budget as B

    payload = {
        "person": person,
        "scope": scope,
        "memory_id": int(r["memory_id"]),
        "sha": L.sha12(r["text"]),
        "op": op,
        "other": str(other or "")[:300],
        "other_id": int(other_id) if other_id is not None else None,
        "reason": str(reason or "")[:60],
    }
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    key = hashlib.sha256(
        f"{ACTION_TYPE}|{person}|{scope}|{r['memory_id']}|{payload['sha']}|{op}".encode()
    ).hexdigest()
    with db.tx() as cx:
        now = db.now()
        cx.execute(
            "INSERT OR IGNORE INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
            " idempotency_key, decision, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(caller)[:80],
                scope,
                B.owner_of(scope),
                origin,
                ACTION_TYPE,
                body,
                hashlib.sha256(body.encode()).hexdigest(),
                key,
                "ask",
                "proposed",
                now,
                now,
            ),
        )
        row = cx.execute("SELECT action_id FROM engine_action WHERE idempotency_key=?", (key,)).fetchone()
    return int(row["action_id"]) if row else None


def _resolve(db, action_id: int, state: str, why: str) -> None:
    with db.tx() as cx:
        cx.execute(
            "UPDATE engine_action SET state=?, result=?, updated_at=? WHERE action_id=? AND state='proposed'",
            (state, json.dumps({"resolved": why}), db.now(), int(action_id)),
        )


def open_proposals(db, person: str, scope: str, limit: int = 10) -> list[dict]:
    """The proposals still waiting for him: {action_id, item (dict), question}. A proposal whose item
    he confirmed after it, or that changed or is gone, is closed here (state done)."""
    from agent_harbor.awareness import learn as L

    out = []
    for a in db.query(
        "SELECT action_id, payload, created_at FROM engine_action WHERE type=? AND state='proposed'"
        " ORDER BY action_id",
        (ACTION_TYPE,),
    ):
        try:
            p = json.loads(a["payload"] or "{}")
        except ValueError:
            continue
        if p.get("person") != person:
            continue
        r = MEM._row(db, person, scope, int(p.get("memory_id") or 0))
        if r is None or r["status"] != "active" or L.sha12(r["text"]) != p.get("sha"):
            _resolve(db, a["action_id"], "done", "item changed or gone")
            continue
        conf = MEM._parse(r["last_confirmed_at"])
        made = MEM._parse(a["created_at"])
        if conf is not None and made is not None and conf > made:
            _resolve(db, a["action_id"], "done", "confirmed")
            continue
        other = p.get("other") or ""
        if p.get("other_id"):  # the newer line as it is now (gone or forgotten: not shown)
            o = MEM._row(db, person, scope, int(p["other_id"]))
            other = o["text"] if o is not None and o["status"] == "active" else ""
        out.append(
            {
                "action_id": int(a["action_id"]),
                "item": MEM.as_dict(r),
                "question": question(p.get("op") or "stale", r["text"], other),
            }
        )
        if len(out) >= limit:
            break
    return out


def expire_proposals(db, now: datetime) -> int:
    cut = _iso(now - timedelta(days=PROPOSAL_DAYS))
    with db.tx() as cx:
        cur = cx.execute(
            "UPDATE engine_action SET state='rejected', result=?, updated_at=? WHERE type=?"
            " AND state='proposed' AND created_at < ?",
            (json.dumps({"resolved": "expired, no answer in 30 days"}), db.now(), ACTION_TYPE, cut),
        )
        return cur.rowcount
