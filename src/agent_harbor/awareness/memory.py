"""Memory: what the agents know about the people they serve (the design notes; task 0077
P1 contract, filled by A1 task 0078).

Every function takes `c` (a sqlite3 connection inside the caller's transaction, or the Database),
`person` and `scope` explicitly; nothing defaults to a person.

    add(c, person, scope, *, kind, subject, text, trust, source_kind, source_ref, created_by,
        aliases=(), data=None, importance=1, sensitivity="normal", expires_at=None,
        status=None) -> int                                  memory_id (an identical live row: its id)
    update(c, person, scope, memory_id, *, actor, origin, text=None, subject=None, aliases=None,
           data=None, reason="", trust=None) -> int          the new (superseding) memory_id
    forget(c, person, scope, memory_id, *, actor, origin, reason="") -> bool
    confirm(c, person, scope, memory_id, *, actor, origin) -> bool
    search(c, person, scope, query, *, kinds=None, limit=20, statuses=("active",)) -> list[dict]
    add_fact(c, person, scope, kind, subject, text, trust, source_kind, source_ref, **kw) -> int | None
        the entry point for other packages (data map, learning, calendar, trackers): validated,
        deduplicated by (person, scope, kind, subject, text); None when refused or a duplicate
    prune_hourly(co, now) -> int     hook (Coordinator.maintenance, hourly): code-only expiry
                                     (design 2.5 part 1) and the 7-day purge of forget undo texts

Visibility (design 1, 2.2, 9): a personal scope sees every row of its person; a family scope
(`family:*`) sees only rows of exactly that scope and never a `private` or `sensitive` item.

Trust comes from the call's origin (EngineDesk's CallContext, set by the coordinator from the
task), never from the model's arguments (design 2.3): his command, his words (act task) and a chat
session acting on his words -> `stated` and active; anything else (a job session, a hand-off of
forwarded content, an engine step) -> `external` and `pending` until he accepts it.

"Forget means forget" (2.4): a forgotten row keeps only its kind, subject and status; text, data
and aliases are blanked (also in the versions it superseded), memory_event keeps only hashes.
The [Undo] of a forget keeps the old text in the `engine_action` undo payload for 7 days;
`prune_hourly` blanks it after that.

Engine ops owned here: memory_add, memory_update, memory_forget, memory_confirm, memory_list,
memory_search. Preview kind owned here: memory_backfill (awareness/memory_backfill.py).

This module stays importable without a database (the engine MCP server imports it to list the
tools): pydantic and the standard library at import time only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from agent_harbor.awareness._db import rows as _rows
from agent_harbor.awareness._db import write as _write
from agent_harbor.engine.ops import _Args

log = logging.getLogger("agent_harbor.awareness.memory")

KINDS = ("person", "place", "preference", "routine", "fact", "topic", "vocabulary")
TRUST = ("stated", "observed", "inferred", "external", "confirmed")
SENSITIVITY = ("normal", "private", "sensitive")
MAX_ACTIVE_PER_PERSON = 600
MAX_SUBJECT = 80
MAX_ALIASES = 5
MAX_ALIAS = 60
STALE_LEARNED_DAYS = 120  # 2.5: inferred/observed never used nor confirmed -> expired
UNDO_KEEP_DAYS = 7  # 2.4: the old text of a forget lives in the undo payload this long
MAX_FORGET_ALL = 40
CONFIDENCE = {"stated": 1.0, "confirmed": 1.0, "observed": 0.7, "inferred": 0.6, "external": 0.5}
TRUST_WEIGHT = {"stated": 1.0, "confirmed": 1.0, "observed": 0.6, "inferred": 0.5, "external": 0.3}
OWNER_ORIGINS = ("command", "words", "chat")  # his command, his words, a chat acting on his words

AVAILABLE_OPS: frozenset[str] = frozenset(
    {"memory_add", "memory_update", "memory_forget", "memory_confirm", "memory_list", "memory_search"}
)
PREVIEW_KINDS: frozenset[str] = frozenset({"memory_backfill"})
SCRUB_RESULT_KINDS: frozenset[str] = frozenset({"memory_backfill"})  # finding 9


class MemoryError(ValueError):
    """A memory line or change that is refused (the text says why, in plain words)."""


# ---- small helpers ----------------------------------------------------------------------------------


def sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now(c) -> str:
    if hasattr(c, "now"):
        return c.now()
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_family(scope: str) -> bool:
    return str(scope or "").startswith("family:")


def _key(text: str) -> str:
    return " ".join(str(text or "").split()).casefold().rstrip(".")


def check_text(text, what: str = "memory line") -> str:
    """One memory line, cleaned (design 2.1: the profile's rules). Raises MemoryError."""
    from agent_harbor import profile as PF

    try:
        return PF.check_line(text, what)
    except PF.ProfileError as e:
        raise MemoryError(str(e)) from None


def check_subject(subject) -> str:
    s = " ".join(str(subject or "").split())
    if not s or len(s) > MAX_SUBJECT:
        raise MemoryError(f"the subject must be 1-{MAX_SUBJECT} characters")
    check_text(s if len(s) >= 3 else s + " __", "subject")  # same refusals (links, numbers, secrets)
    return s


def check_aliases(aliases) -> list[str]:
    out: list[str] = []
    for a in list(aliases or ())[:MAX_ALIASES]:
        a = " ".join(str(a or "").split())
        if not a:
            continue
        if len(a) > MAX_ALIAS:
            raise MemoryError(f"an alias is longer than {MAX_ALIAS} characters")
        check_text(a if len(a) >= 3 else a + " __", "alias")
        if a.casefold() not in (x.casefold() for x in out):
            out.append(a)
    return out


def _check_data(data) -> str:
    if data is None:
        return "{}"
    if not isinstance(data, dict):
        raise MemoryError("data must be an object")
    body = json.dumps(data, sort_keys=True, ensure_ascii=False)
    if len(body) > 1000:
        raise MemoryError("data is too large")
    for v in data.values():  # the same refusals as the text: no link, number or secret hidden here
        if isinstance(v, str) and v.strip():
            check_text(v if len(v.strip()) >= 3 else v + " __", "data value")
    return body


def _visible(person: str, scope: str, alias: str = "") -> tuple[str, tuple]:
    """SQL filter: what a call in (person, scope) may see (design 1, 2.2)."""
    p = f"{alias}." if alias else ""
    if is_family(scope):
        return f"{p}person=? AND {p}scope=? AND {p}sensitivity='normal'", (person, scope)
    return f"{p}person=?", (person,)


def _row(c, person: str, scope: str, memory_id: int):
    where, args = _visible(person, scope)
    r = _rows(c, f"SELECT * FROM memory_item WHERE memory_id=? AND {where}", (int(memory_id), *args))
    return r[0] if r else None


def _event(
    cx,
    now: str,
    row,
    op: str,
    before: str | None,
    after: str | None,
    actor: str,
    origin: str,
    reason: str = "",
):
    cx.execute(
        "INSERT INTO memory_event (memory_id, person, scope, op, before_sha256, after_sha256, actor,"
        " origin, reason, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            int(row["memory_id"]),
            row["person"],
            row["scope"],
            op,
            sha(before),
            sha(after),
            str(actor)[:80],
            str(origin)[:40],
            str(reason or "")[:300],
            now,
        ),
    )


def _tx(c, fn):
    """Run fn(conn, now) in the caller's transaction (or one of the Database), with its clock."""
    now = _now(c)
    return _write(c, lambda cx: fn(cx, now))


def as_dict(r) -> dict:
    d = {k: r[k] for k in r.keys()}
    for k in ("aliases", "data"):
        try:
            d[k] = json.loads(d.get(k) or ("[]" if k == "aliases" else "{}"))
        except ValueError:
            d[k] = [] if k == "aliases" else {}
    return d


# ---- writes -----------------------------------------------------------------------------------------


def add(
    c,
    person: str,
    scope: str,
    *,
    kind: str,
    subject: str,
    text: str,
    trust: str,
    source_kind: str,
    source_ref: str,
    created_by: str,
    aliases=(),
    data: dict | None = None,
    importance: int = 1,
    sensitivity: str = "normal",
    expires_at: str | None = None,
    status: str | None = None,
    confidence: float | None = None,
) -> int:
    """One validated item. Raises MemoryError when refused. An identical live item (same person,
    scope, kind, subject and text, active or pending) is not duplicated: its id is returned."""
    if not person or not scope:
        raise MemoryError("person and scope are required")
    if kind not in KINDS:
        raise MemoryError(f"unknown kind {kind!r}")
    if trust not in TRUST:
        raise MemoryError(f"unknown trust {trust!r}")
    if sensitivity not in SENSITIVITY:
        raise MemoryError(f"unknown sensitivity {sensitivity!r}")
    subject, text = check_subject(subject), check_text(text)
    al = check_aliases(aliases)
    body = _check_data(data)
    if status is None:
        status = "pending" if trust == "external" else "active"
    if trust == "external" and status == "active":
        raise MemoryError("text from others becomes memory only after his tap")  # 2.6
    if status not in ("pending", "active"):
        raise MemoryError("a new item is active or pending")
    imp = max(0, min(2, int(importance)))
    if trust == "external":
        imp = min(imp, 1)
    exp = None
    if expires_at:
        d = _parse(expires_at)
        if d is None:
            raise MemoryError("expires_at must be an ISO date or date-time")
        exp = _iso(d)
    conf = CONFIDENCE[trust] if confidence is None else max(0.0, min(1.0, float(confidence)))

    def fn(cx, now):
        for r in cx.execute(
            "SELECT memory_id, subject, text FROM memory_item WHERE person=? AND scope=? AND kind=?"
            " AND status IN ('active','pending')",
            (person, scope, kind),
        ).fetchall():
            if _key(r["subject"]) == _key(subject) and _key(r["text"]) == _key(text):
                return int(r["memory_id"])
        cur = cx.execute(
            "INSERT INTO memory_item (person, scope, kind, subject, aliases, text, data, trust,"
            " source_kind, source_ref, confidence, importance, sensitivity, status, expires_at,"
            " last_confirmed_at, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                person,
                scope,
                kind,
                subject,
                json.dumps(al, ensure_ascii=False),
                text,
                body,
                trust,
                str(source_kind)[:40],
                str(source_ref or "")[:200],
                conf,
                imp,
                sensitivity,
                status,
                exp,
                now if trust in ("stated", "confirmed") else None,
                str(created_by)[:80],
                now,
                now,
            ),
        )
        mid = int(cur.lastrowid)
        row = cx.execute("SELECT * FROM memory_item WHERE memory_id=?", (mid,)).fetchone()
        _event(cx, now, row, "create", None, text, created_by, source_kind)
        return mid

    return _tx(c, fn)


def add_fact(
    c,
    person: str,
    scope: str,
    kind: str,
    subject: str,
    text: str,
    trust: str,
    source_kind: str,
    source_ref: str,
    *,
    status: str | None = None,
    importance: int = 1,
    created_by: str | None = None,
    aliases=(),
    data: dict | None = None,
) -> int | None:
    """Other packages' entry point: None when refused or already known (never raises for that)."""
    try:
        sub = check_subject(subject)
        txt = check_text(text)
    except MemoryError as e:
        log.info("memory fact refused (%s): %s", source_kind, e)
        return None
    where, args = _visible(person, scope)
    for r in _rows(
        c,
        f"SELECT subject, text FROM memory_item WHERE {where} AND kind=? AND status IN ('active','pending')",
        (*args, kind),
    ):
        if _key(r["subject"]) == _key(sub) and _key(r["text"]) == _key(txt):
            return None
    try:
        return add(
            c,
            person,
            scope,
            kind=kind,
            subject=sub,
            text=txt,
            trust=trust,
            source_kind=source_kind,
            source_ref=source_ref,
            created_by=created_by or f"system:{source_kind}",
            status=status,
            importance=importance,
            aliases=aliases,
            data=data,
        )
    except MemoryError as e:
        log.info("memory fact refused (%s): %s", source_kind, e)
        return None


def update(
    c,
    person: str,
    scope: str,
    memory_id: int,
    *,
    actor: str,
    origin: str,
    text: str | None = None,
    subject: str | None = None,
    aliases=None,
    data: dict | None = None,
    reason: str = "",
    trust: str | None = None,
) -> int:
    """Supersede an item with a corrected copy (the old row stays as history, status superseded).
    Returns the new id. Raises MemoryError."""
    new_text = check_text(text) if text is not None else None
    new_subject = check_subject(subject) if subject is not None else None
    new_aliases = check_aliases(aliases) if aliases is not None else None
    new_data = _check_data(data) if data is not None else None
    if trust is not None and trust not in TRUST:
        raise MemoryError(f"unknown trust {trust!r}")

    def fn(cx, now):
        old = _row(cx, person, scope, memory_id)
        if old is None or old["status"] not in ("active", "pending"):
            raise MemoryError(f"no memory {memory_id}")
        t = trust or old["trust"]
        status = "pending" if t == "external" else "active"
        cur = cx.execute(
            "INSERT INTO memory_item (person, scope, kind, subject, aliases, text, data, trust,"
            " source_kind, source_ref, confidence, importance, sensitivity, status, supersedes_id,"
            " expires_at, last_confirmed_at, last_used_at, use_count, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                old["person"],
                old["scope"],
                old["kind"],
                new_subject or old["subject"],
                json.dumps(new_aliases, ensure_ascii=False) if new_aliases is not None else old["aliases"],
                new_text or old["text"],
                new_data if new_data is not None else old["data"],
                t,
                "correction",
                f"memory:{int(old['memory_id'])}",
                CONFIDENCE[t] if trust else old["confidence"],
                old["importance"],
                old["sensitivity"],
                status,
                int(old["memory_id"]),
                old["expires_at"],
                now if t in ("stated", "confirmed") else old["last_confirmed_at"],
                old["last_used_at"],
                old["use_count"],
                str(actor)[:80],
                now,
                now,
            ),
        )
        nid = int(cur.lastrowid)
        cx.execute(
            "UPDATE memory_item SET status='superseded', updated_at=? WHERE memory_id=?",
            (now, old["memory_id"]),
        )
        new = cx.execute("SELECT * FROM memory_item WHERE memory_id=?", (nid,)).fetchone()
        _event(cx, now, old, "supersede", old["text"], new["text"], actor, origin, reason)
        _event(cx, now, new, "edit", old["text"], new["text"], actor, origin, reason)
        return nid

    return _tx(c, fn)


def snapshot(c, person: str, scope: str, memory_id: int) -> dict | None:
    """What a forget [Undo] needs to restore (kept in the engine_action undo payload, 7 days)."""
    r = _row(c, person, scope, memory_id)
    if r is None:
        return None
    keep = ("memory_id", "subject", "aliases", "text", "data", "status", "trust")
    return {k: r[k] for k in keep}


def forget(c, person: str, scope: str, memory_id: int, *, actor: str, origin: str, reason: str = "") -> bool:
    """Blank text, data and aliases (status forgotten); memory_event keeps only hashes. A pending
    item that is forgotten is recorded as a 'reject'. False when there is nothing to forget."""

    def fn(cx, now):
        r = _row(cx, person, scope, memory_id)
        if r is None or r["status"] == "forgotten":
            return False
        versions = _chain_rows(cx, r)  # the item, the versions it superseded and the merged rows
        cx.execute(
            "UPDATE memory_item SET status='forgotten', text='', data='{}', aliases='[]', updated_at=?"
            " WHERE memory_id=?",
            (now, int(memory_id)),
        )
        _event(
            cx,
            now,
            r,
            "reject" if r["status"] == "pending" else "forget",
            r["text"],
            None,
            actor,
            origin,
            reason,
        )
        # the earlier versions it superseded and the duplicates merged into it (review round 1,
        # finding 2) carry the same words: blanked too (status kept)
        chain = [int(memory_id)]
        for old in versions[1:]:
            if old["text"]:
                cx.execute(
                    "UPDATE memory_item SET text='', data='{}', aliases='[]', updated_at=? WHERE memory_id=?",
                    (now, int(old["memory_id"])),
                )
                _event(cx, now, old, "forget", old["text"], None, actor, origin, "linked version")
            chain.append(int(old["memory_id"]))
        # finding 9: the review's open questions about these items keep no words either, and the
        # history keeps no reason text (only the "by:<id>" merge links, ids and codes)
        for mid in chain:
            cx.execute(
                "UPDATE memory_event SET reason='' WHERE memory_id=? AND reason NOT LIKE ?",
                (mid, f"{MERGED_INTO}%"),
            )
            cx.execute(
                "UPDATE engine_action SET payload=json_set(payload, '$.other', '', '$.reason', ''),"
                " state=CASE WHEN state='proposed' THEN 'done' ELSE state END, updated_at=?"
                " WHERE type='memory_proposal' AND json_valid(payload)"
                " AND (json_extract(payload, '$.memory_id')=? OR json_extract(payload, '$.other_id')=?)",
                (now, mid, mid),
            )
        # the change log of other tables must not keep the forgotten words either: the result text
        # of earlier engine actions on these items ("Remembered: ...") is blanked (payloads hold
        # hashes only, see _plan_add)
        for mid in chain:
            cx.execute(
                "UPDATE engine_action SET result=json_set(COALESCE(result,'{}'), '$.text', 'Forgotten.')"
                " WHERE external_id=? AND type IN ('memory_add','memory_update','memory_confirm')",
                (f"memory:{mid}",),
            )
        # task 0091 I1: the outbox copies too (the "Remembered: ..." line, /memory lists). Review
        # round 1 (finding 8): only messages in his private chat, of the memory-card and
        # confirmation kinds, and only whole renderings of the item; never a bare word elsewhere
        for oid, text in _message_hits(cx, person, versions).items():
            cx.execute("UPDATE outbound_message SET text=? WHERE id=?", (text, oid))
        return True

    return _tx(c, fn)


FORGOTTEN_LINE = "(forgotten)"  # what a confirmation line of a forgotten item becomes
MEMORY_OUT_KINDS = ("engine", "coordinator")  # act.OUT_KIND (confirmations), /memory cards


def _renderings(r) -> list[tuple[str, str]]:
    """(head, tail) pairs: the whole ways this item version is shown (head + text + tail): the
    confirmation lines of the engine ops and the /memory card lines (gateway/memory_command)."""
    mid, kind, subject = int(r["memory_id"]), r["kind"], r["subject"]
    card = f"{mid}. [{kind}] {subject}: "
    return [
        ("Remembered: ", ""),
        ("Confirmed: ", ""),
        ("Changed: ", ""),
        (f"Noted as pending (memory {mid}); Owner accepts it before it is used: ", ""),
        (card, ""),
        (card, " (learned)"),
        *(
            (f"Memory {mid} [{kind}] {subject}: ", t)
            for t in ("", " (learned)", " (pending)", " (learned) (pending)")
        ),
    ]


def _blank_line(line: str, text: str, forms) -> str | None:
    """The line with this item's words replaced, when the line ENDS with a whole rendering of it
    (after a speaker prefix such as "Pilot: "); else None."""
    for head, tail in forms:
        whole = head + text + tail
        if line.endswith(whole):
            before = line[: len(line) - len(whole)]
            if before == "" or before.endswith((" ", ":")):
                return before + head + FORGOTTEN_LINE + tail
    return None


def _message_hits(c, person: str, versions) -> dict[int, str]:
    """outbound id -> its text with these item versions blanked, for the messages of `person`'s
    private chat (kinds MEMORY_OUT_KINDS) that show one of them as a whole line."""
    uid = _rows(c, "SELECT telegram_user_id FROM profile_person WHERE person=?", (person,))
    chat = uid[0]["telegram_user_id"] if uid else None
    if chat is None:
        return {}
    out: dict[int, str] = {}
    for r in versions:
        t = str(r["text"] or "")
        if len(t) < 3:
            continue
        forms = _renderings(r)
        for o in _rows(
            c,
            "SELECT id, text FROM outbound_message WHERE chat_id=? AND kind IN (?,?) AND instr(text, ?) > 0",
            (int(chat), *MEMORY_OUT_KINDS, t),
        ):
            cur = out.get(int(o["id"]), o["text"])
            lines, changed = cur.split("\n"), False
            for i, ln in enumerate(lines):
                nl = _blank_line(ln, t, forms)
                if nl is not None:
                    lines[i], changed = nl, True
            if changed:
                out[int(o["id"])] = "\n".join(lines)
    return out


MERGED_INTO = "by:"  # memory_event.reason of a consolidation supersede: "by:<target id> <code>"


def _chain_rows(c, r, limit: int = 50) -> list:
    """The item first, then every row that carries its words: the versions it superseded
    (supersedes_id) and the rows consolidation merged into it or into one of those (the
    memory_event link "by:<id>", review round 1 finding 2), transitively. What a forget blanks."""
    out, seen, todo = [], set(), [r]
    while todo and len(out) < limit:
        x = todo.pop(0)
        if x is None or int(x["memory_id"]) in seen:
            continue
        seen.add(int(x["memory_id"]))
        out.append(x)
        mid = int(x["memory_id"])
        if x["supersedes_id"] is not None:
            todo += _rows(c, "SELECT * FROM memory_item WHERE memory_id=?", (int(x["supersedes_id"]),))
        todo += _rows(
            c,
            "SELECT m.* FROM memory_item m WHERE m.person=? AND m.memory_id IN (SELECT memory_id FROM"
            " memory_event WHERE op='supersede' AND (reason=? OR reason LIKE ?))",
            (x["person"], f"{MERGED_INTO}{mid}", f"{MERGED_INTO}{mid} %"),
        )
    return out


def confirmation_messages(c, person: str, scope: str, ids) -> list[int]:
    """Outbox ids of SENT messages in his private chat that show these visible items as a whole
    line (the "Remembered: ..." line, a /memory card; `_message_hits`). Read before a forget;
    after it the Telegram side edits them to their blanked text (gateway/memory_command).
    Changes nothing."""
    out: list[int] = []
    for i in ids:
        r = _row(c, person, scope, int(i))
        if r is None:
            continue
        for oid in _message_hits(c, person, _chain_rows(c, r)):
            sent = _rows(
                c, "SELECT 1 FROM outbound_message WHERE id=? AND telegram_message_id IS NOT NULL", (oid,)
            )
            if sent and oid not in out:
                out.append(oid)
    return out


def restore(c, person: str, scope: str, snap: dict, *, actor: str, origin: str) -> bool:
    """The [Undo] of a forget: the item comes back as it was (only within the 7 days)."""

    def fn(cx, now):
        r = _row(cx, person, scope, int(snap["memory_id"]))
        if r is None or r["status"] != "forgotten":
            return False
        text = check_text(snap.get("text"))
        status = snap.get("status") if snap.get("status") in ("active", "pending") else "active"
        cx.execute(
            "UPDATE memory_item SET status=?, text=?, data=?, aliases=?, subject=?, updated_at=?"
            " WHERE memory_id=?",
            (
                status,
                text,
                snap.get("data") or "{}",
                snap.get("aliases") or "[]",
                snap.get("subject") or r["subject"],
                now,
                int(r["memory_id"]),
            ),
        )
        _event(cx, now, r, "restore", None, text, actor, origin, "undo")
        return True

    return _tx(c, fn)


def revert(c, person: str, scope: str, new_id: int, *, actor: str, origin: str) -> bool:
    """The [Undo] of an update: the corrected copy goes, the old row is active again."""

    def fn(cx, now):
        new = _row(cx, person, scope, new_id)
        if new is None or new["status"] not in ("active", "pending") or new["supersedes_id"] is None:
            return False
        old = _row(cx, person, scope, int(new["supersedes_id"]))
        if old is None or old["status"] != "superseded":
            return False
        cx.execute(
            "UPDATE memory_item SET status='superseded', updated_at=? WHERE memory_id=?", (now, new_id)
        )
        back = "pending" if old["trust"] == "external" else "active"
        cx.execute(
            "UPDATE memory_item SET status=?, updated_at=? WHERE memory_id=?", (back, now, old["memory_id"])
        )
        _event(cx, now, new, "supersede", new["text"], old["text"], actor, origin, "undo")
        _event(cx, now, old, "restore", None, old["text"], actor, origin, "undo")
        return True

    return _tx(c, fn)


def confirm(c, person: str, scope: str, memory_id: int, *, actor: str, origin: str) -> bool:
    """His tap or his word: a learned or pending item becomes `confirmed` and active."""

    def fn(cx, now):
        r = _row(cx, person, scope, memory_id)
        if r is None or r["status"] not in ("active", "pending"):
            return False
        trust = r["trust"] if r["trust"] == "stated" else "confirmed"
        cx.execute(
            "UPDATE memory_item SET trust=?, status='active', confidence=1.0, last_confirmed_at=?,"
            " updated_at=? WHERE memory_id=?",
            (trust, now, now, int(memory_id)),
        )
        _event(cx, now, r, "confirm", r["text"], r["text"], actor, origin)
        return True

    return _tx(c, fn)


def unconfirm(c, person: str, scope: str, memory_id: int, prev: dict, *, actor: str, origin: str) -> bool:
    """The [Undo] of a confirm: trust, status and confidence as they were."""

    def fn(cx, now):
        r = _row(cx, person, scope, memory_id)
        if r is None or r["status"] not in ("active", "pending"):
            return False
        trust = prev.get("trust") if prev.get("trust") in TRUST else r["trust"]
        status = prev.get("status") if prev.get("status") in ("active", "pending") else r["status"]
        cx.execute(
            "UPDATE memory_item SET trust=?, status=?, confidence=?, updated_at=? WHERE memory_id=?",
            (trust, status, float(prev.get("confidence") or CONFIDENCE[trust]), now, int(memory_id)),
        )
        _event(cx, now, r, "edit", r["text"], r["text"], actor, origin, "undo of confirm")
        return True

    return _tx(c, fn)


# ---- reads ------------------------------------------------------------------------------------------

_TOKEN = re.compile(r"\w+", re.UNICODE)
_STOP = frozenset(
    "the a an my our his her their thing things stuff about for of with that this these those on to and "
    "or one what who where when is are was do does know you me everything all el la los las lo un una "
    "de del mi mis tu su sus cosa cosas eso esto ese esa y o que sobre todo memory remember".split()
)


def words_of(text: str) -> list[str]:
    toks = [t.casefold() for t in _TOKEN.findall(str(text or ""))]
    return [t for t in toks if len(t) >= 2 and t not in _STOP][:12]


def _fts_query(words: list[str], any_word: bool) -> str:
    # each word quoted (no FTS syntax from the caller) and matched as a prefix
    parts = ['"' + w.replace('"', "") + '"*' for w in words]
    return (" OR " if any_word else " ").join(parts)


def search(
    c,
    person: str,
    scope: str,
    query: str,
    *,
    kinds=None,
    limit: int = 20,
    statuses: tuple[str, ...] = ("active",),
) -> list[dict]:
    """FTS5 over subject, aliases and text, within what (person, scope) may see. All words first;
    when nothing has them all, any word. Ranked by match, then importance and use."""
    words = words_of(query)
    if not words:
        return []
    where, args = _visible(person, scope, "m")
    st = tuple(s for s in statuses if s in ("active", "pending", "superseded", "expired"))
    if not st:
        return []
    sql = (
        "SELECT m.* FROM memory_fts f JOIN memory_item m ON m.memory_id = f.rowid"
        f" WHERE memory_fts MATCH ? AND {where} AND m.status IN ({','.join('?' * len(st))})"
    )
    params: list = [*args, *st]
    ks = [k for k in (kinds or ()) if k in KINDS]
    if ks:
        sql += f" AND m.kind IN ({','.join('?' * len(ks))})"
        params += ks
    sql += " ORDER BY bm25(memory_fts), m.importance DESC, m.use_count DESC, m.memory_id DESC LIMIT ?"
    lim = max(1, min(int(limit), 100))
    for any_word in (False, True):
        try:
            found = _rows(c, sql, (_fts_query(words, any_word), *params, lim))
        except sqlite3.Error as e:
            log.info("memory search failed: %s", e)
            return []
        if found:
            return [as_dict(r) for r in found]
        if len(words) == 1:
            break
    return []


def list_items(
    c,
    person: str,
    scope: str,
    *,
    kind: str | None = None,
    subject: str | None = None,
    status: str = "active",
    limit: int = 50,
    order: str = "recent",
) -> list[dict]:
    where, args = _visible(person, scope)
    sql, params = f"SELECT * FROM memory_item WHERE {where} AND status=?", [*args, status]
    if kind in KINDS:
        sql += " AND kind=?"
        params.append(kind)
    if subject:
        sql += " AND subject=? COLLATE NOCASE"
        params.append(subject.strip())
    sql += (
        " ORDER BY use_count DESC, importance DESC, memory_id DESC"
        if order == "used"
        else " ORDER BY memory_id DESC"
    )
    return [as_dict(r) for r in _rows(c, sql + " LIMIT ?", (*params, max(1, min(int(limit), 200))))]


def counts(c, person: str, scope: str) -> dict[str, int]:
    where, args = _visible(person, scope)
    return {
        r["kind"]: int(r["n"])
        for r in _rows(
            c,
            f"SELECT kind, COUNT(*) AS n FROM memory_item WHERE {where} AND status='active' GROUP BY kind",
            args,
        )
    }


DORMANT = ("expired", "superseded")


def about(c, person: str, scope: str, what: str, statuses=("active", "pending")) -> list[dict]:
    """Every item in `statuses` (default: live) whose subject or alias matches `what` (design 2.4
    "forget everything about X"): equal ignoring case, or every word of `what` in the subject."""
    k = _key(what)
    ws = set(words_of(what))
    if not k:
        return []
    where, args = _visible(person, scope)
    marks = ",".join("?" for _ in statuses)
    out = []
    for r in _rows(
        c, f"SELECT * FROM memory_item WHERE {where} AND status IN ({marks})", (*args, *statuses)
    ):
        d = as_dict(r)
        names = [d["subject"], *[str(a) for a in d["aliases"]]]
        if any(_key(n) == k for n in names) or (ws and ws <= set(words_of(d["subject"]))):
            out.append(d)
    return out


def line(d: dict) -> str:
    learned = " (learned)" if d.get("trust") in ("observed", "inferred") else ""
    pend = " (pending)" if d.get("status") == "pending" else ""
    return f"Memory {d['memory_id']} [{d['kind']}] {d['subject']}: {d['text']}{learned}{pend}"


# ---- pruning (design 2.5 part 1: code, hourly, no model) --------------------------------------------


def score(d, now: datetime) -> float:
    last = _parse(d["last_used_at"]) or _parse(d["last_confirmed_at"]) or _parse(d["created_at"]) or now
    days = max(0.0, (now - last).total_seconds() / 86400)
    return (
        TRUST_WEIGHT.get(d["trust"], 0.3)
        * float(d["confidence"] or 0)
        * (1 + math.log(1 + int(d["use_count"] or 0)))
        * math.exp(-days / 180)
    )


def prune(db, now: datetime) -> int:
    """Expiry, stale learned items, the 600 cap, and the 7-day purge of forget undo texts."""
    now_s = _iso(now)
    changed = 0

    def expire(cx, r, reason):
        cx.execute(
            "UPDATE memory_item SET status='expired', updated_at=? WHERE memory_id=?", (now_s, r["memory_id"])
        )
        _event(cx, now_s, r, "expire", r["text"], r["text"], "maintenance", "prune", reason)

    def fn(cx, _now_s):
        nonlocal changed
        for r in cx.execute(
            "SELECT * FROM memory_item WHERE status IN ('active','pending') AND expires_at IS NOT NULL"
            " AND expires_at <= ?",
            (now_s,),
        ).fetchall():
            expire(cx, r, "expires_at passed")
            changed += 1
        stale = _iso(now - timedelta(days=STALE_LEARNED_DAYS))
        for r in cx.execute(
            "SELECT * FROM memory_item WHERE status='active' AND trust IN ('inferred','observed')"
            " AND use_count=0 AND last_used_at IS NULL AND last_confirmed_at IS NULL AND created_at < ?",
            (stale,),
        ).fetchall():
            expire(cx, r, f"never used or confirmed in {STALE_LEARNED_DAYS} days")
            changed += 1
        for p in cx.execute(
            "SELECT person, COUNT(*) AS n FROM memory_item WHERE status='active'"
            " GROUP BY person HAVING n > ?",
            (MAX_ACTIVE_PER_PERSON,),
        ).fetchall():
            over = int(p["n"]) - MAX_ACTIVE_PER_PERSON
            # core items (importance 2) are never expired by the cap; the lowest score goes first
            cand = cx.execute(
                "SELECT * FROM memory_item WHERE status='active' AND person=? AND importance < 2",
                (p["person"],),
            ).fetchall()
            for r in sorted(cand, key=lambda r: (score(r, now), r["memory_id"]))[:over]:
                expire(cx, r, f"over the {MAX_ACTIVE_PER_PERSON} cap")
                changed += 1
        # 2.4: after 7 days the old text of a forget is blanked from its undo payload
        cut = _iso(now - timedelta(days=UNDO_KEEP_DAYS))
        for a in cx.execute(
            "SELECT action_id, result FROM engine_action WHERE type='memory_forget' AND created_at < ?"
            " AND result LIKE '%\"restore\"%'",
            (cut,),
        ).fetchall():
            try:
                res = json.loads(a["result"] or "{}")
            except ValueError:
                res = {}
            res["undo"] = None
            res["undo_purged"] = now_s
            cx.execute(
                "UPDATE engine_action SET result=?, updated_at=? WHERE action_id=?",
                (json.dumps(res, sort_keys=True, ensure_ascii=False), now_s, a["action_id"]),
            )
            changed += 1

    _tx(db, fn)
    return changed


def prune_hourly(co, now) -> int:
    """Hook (hooks.HOOKS memory_prune, every 3600 s, no switch). Never raises."""
    try:
        return prune(co.db, now)
    except Exception:  # noqa: BLE001 - maintenance must go on
        log.exception("memory prune failed")
        return 0


def backfill_tick(co, now) -> int:
    """Hook (hooks.HOOKS memory_backfill, every 60 s, switch memory_backfill): the one-time
    backfill (design 2.3 e) and its card held to 07:40 (awareness/memory_backfill.py)."""
    from agent_harbor.awareness import memory_backfill as MB

    return MB.tick(co, now)


def preview_run(cfg, eng: dict, tick) -> dict:
    """Worker side of the memory_backfill preview / backfill step (worker/memory_backfill_worker.py;
    called only by worker/preview_runner.py, so the coordinator never loads the worker reads)."""
    import importlib

    return importlib.import_module("agent_harbor.worker.memory_backfill_worker").run(cfg, eng, tick)


# ---- engine ops (task 0077 delegation; EngineDesk.call is the coordinator's check) ------------------


class _Ref(_Args):
    id: int | None = Field(default=None, ge=1, le=10**9, description="The memory number.")
    ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Words naming it when you do not know the number.",
    )


class MemoryAdd(_Args):
    """Remember one line. Trust and source come from who asked (never an argument)."""

    kind: Literal["person", "place", "preference", "routine", "fact", "topic", "vocabulary"]
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT, description="Short key: 'Andy', 'dentist'.")
    text: str = Field(
        min_length=3, max_length=300, description="One plain line, no links, numbers or secrets."
    )
    aliases: list[str] = Field(default_factory=list, max_length=MAX_ALIASES)
    importance: int = Field(default=1, ge=0, le=2, description="0 low, 1 normal, 2 core.")
    sensitivity: Literal["normal", "private", "sensitive"] = "normal"
    expires_at: str | None = Field(
        default=None, max_length=40, description="ISO date when it stops being true."
    )


class MemoryUpdate(_Ref):
    text: str | None = Field(default=None, min_length=3, max_length=300)
    subject: str | None = Field(default=None, min_length=1, max_length=MAX_SUBJECT)
    aliases: list[str] | None = Field(default=None, max_length=MAX_ALIASES)
    reason: str = Field(default="", max_length=300, description="What he said, in one plain line.")
    # the [Undo] path only (origin 'undo', set by the coordinator); never listed to a model
    undo: SkipJsonSchema[dict | None] = None

    @model_validator(mode="after")
    def _one(self):
        if self.undo is None and (self.id is None) == (self.ref is None):
            raise ValueError("give exactly one of id or ref")
        return self


class MemoryForget(_Ref):
    about: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Forget EVERYTHING about this subject (Owner confirms with one tap).",
    )
    ids: SkipJsonSchema[list[int] | None] = None  # Telegram's confirm button only (origin 'command')
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _one(self):
        if sum(x is not None for x in (self.id, self.ref, self.about, self.ids)) != 1:
            raise ValueError("give exactly one of id, ref or about")
        return self


class MemoryConfirm(_Ref):
    @model_validator(mode="after")
    def _one(self):
        if (self.id is None) == (self.ref is None):
            raise ValueError("give exactly one of id or ref")
        return self


class MemoryList(_Args):
    kind: Literal["person", "place", "preference", "routine", "fact", "topic", "vocabulary"] | None = None
    subject: str | None = Field(default=None, max_length=MAX_SUBJECT)
    status: Literal["active", "pending"] = "active"


class MemorySearch(_Args):
    query: str = Field(min_length=1, max_length=200)
    kinds: list[Literal["person", "place", "preference", "routine", "fact", "topic", "vocabulary"]] = Field(
        default_factory=list, max_length=7
    )


ARGS: dict = {
    "memory_add": MemoryAdd,
    "memory_update": MemoryUpdate,
    "memory_forget": MemoryForget,
    "memory_confirm": MemoryConfirm,
    "memory_list": MemoryList,
    "memory_search": MemorySearch,
}


def origin_trust(ctx) -> tuple[str, str, str]:
    """(trust, source_kind, created_by) from the call's origin (design 2.3), never from arguments."""
    if ctx.origin in ("command", "words"):
        return (
            "stated",
            "chat",
            f"telegram:{ctx.owner}" if not str(ctx.actor).startswith("telegram:") else ctx.actor,
        )
    if ctx.origin == "chat":
        return "stated", "chat", str(ctx.caller)
    if str(ctx.origin).startswith("job:"):
        return "external", "job", str(ctx.origin)
    return "external", str(ctx.origin)[:20] or "engine", str(ctx.caller)


def _person(desk, ctx) -> str:
    """The person of the call's scope, resolved once (profile.person_of_scope); a family scope has
    no profile of its own, so its owner is the person."""
    from agent_harbor import profile as PF

    with desk.db.tx() as c:
        p = PF.person_of_scope(c, ctx.scope)
    p = p or ctx.owner
    if not p:
        raise _refused("no person for this scope")
    return p


def _refused(msg: str):
    from agent_harbor.engine.act import Refused

    return Refused(msg)


def _created_by(desk, ctx, person: str) -> str:
    trust, _, by = origin_trust(ctx)
    if trust == "stated" and ctx.origin in ("command", "words"):
        from agent_harbor import profile as PF

        uid = PF.ProfileStore(desk.db).user_for_person(person)
        if uid is None:
            uid = getattr(desk.cfg, "authorized_user_id", None)
        return f"telegram:{uid}" if uid is not None else f"telegram:{person}"
    return by


def _target(desk, ctx, person: str, a, statuses=("active", "pending")) -> dict:
    from agent_harbor.engine.act import MAX_OPTIONS, Ambiguous

    if a.id is not None:
        r = _row(desk.db, person, ctx.scope, a.id)
        if r is None or r["status"] not in statuses:
            raise _refused(f"no memory {a.id}")
        return as_dict(r)
    hits = search(desk.db, person, ctx.scope, a.ref, limit=50, statuses=statuses)
    exact = [h for h in hits if _key(h["text"]) == _key(a.ref)]
    hits = exact if len(exact) == 1 else hits
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise _refused(f"nothing remembered matches {a.ref!r}")
    if len(hits) > MAX_OPTIONS:
        listed = "; ".join(f"memory {h['memory_id']}: {h['text'][:40]}" for h in hits[:10])
        raise _refused(f"{len(hits)} memories match {a.ref!r}; give the number ({listed})")
    raise Ambiguous("memory", a.ref, [(int(h["memory_id"]), f"{h['subject']}: {h['text']}") for h in hits])


def _owner_only(ctx, what: str) -> None:
    if ctx.origin not in (*OWNER_ORIGINS, "undo"):
        raise _refused(f"only Owner's own words can {what}")


TAP_ORIGINS = ("command", "undo")  # his own tap or slash command, and the [Undo] of one


def _no_trust_raise(ctx, d: dict, what: str) -> None:
    """Review round 1, finding 1: a session (chat, act, job, hand-off) may read injected content,
    so it may never raise the trust of an existing row. Confirming, accepting or editing a
    `pending` or `external` row is his own tap or slash command only (origin 'command')."""
    if ctx.origin in TAP_ORIGINS:
        return
    if d.get("status") == "pending" or d.get("trust") == "external":
        raise _refused(f"only Owner's own tap can {what} a pending item")


def engine_op(desk, ctx, op: str, a):
    person = _person(desk, ctx)
    if op == "memory_search":
        found = search(desk.db, person, ctx.scope, a.query, kinds=a.kinds or None, limit=20)
        if not found:
            return "Nothing remembered matches.", {"memories": []}
        return "\n".join(line(d) for d in found), {"memories": [_brief(d) for d in found]}
    if op == "memory_list":
        items = list_items(desk.db, person, ctx.scope, kind=a.kind, subject=a.subject, status=a.status)
        if not items:
            return "Nothing remembered." if a.status == "active" else "Nothing pending.", {"memories": []}
        return "\n".join(line(d) for d in items), {"memories": [_brief(d) for d in items]}
    plan = {
        "memory_add": _plan_add,
        "memory_update": _plan_update,
        "memory_forget": _plan_forget,
        "memory_confirm": _plan_confirm,
    }[op]
    return plan(desk, ctx, person, a)


def _s(n) -> str:
    return "" if (len(n) if isinstance(n, (list, tuple)) else n) == 1 else "s"


def _brief(d: dict) -> dict:
    keep = ("memory_id", "kind", "subject", "text", "trust", "status", "importance", "sensitivity")
    return {k: d.get(k) for k in keep}


def _plan_add(desk, ctx, person, a):
    trust, source_kind, _ = origin_trust(ctx)
    created_by = _created_by(desk, ctx, person)
    try:  # refuse a bad line before anything is recorded
        text, subject = check_text(a.text), check_subject(a.subject)
        aliases = check_aliases(a.aliases)
    except MemoryError as e:
        raise _refused(str(e)) from None
    # the payload names no words (forget means forget: the engine_action row keeps hashes only)
    payload = {
        "kind": a.kind,
        "subject_sha256": sha(_key(subject)),
        "text_sha256": sha(_key(text)),
        "scope": ctx.scope,
        "trust": trust,
    }

    def run():
        try:
            mid = add(
                desk.db,
                person,
                ctx.scope,
                kind=a.kind,
                subject=subject,
                text=text,
                trust=trust,
                source_kind=source_kind,
                source_ref=f"task:{ctx.task_id}" if ctx.task_id else f"{ctx.origin}",
                created_by=created_by,
                aliases=aliases,
                importance=a.importance,
                sensitivity=a.sensitivity,
                expires_at=a.expires_at,
            )
        except MemoryError as e:
            raise _refused(str(e)) from None
        if trust == "external":
            msg = f"Noted as pending (memory {mid}); Owner accepts it before it is used: {text}"
        else:
            msg = f"Remembered: {text}"
        return (
            msg,
            {"memory_id": mid, "trust": trust, "status": "pending" if trust == "external" else "active"},
            ({"op": "memory_forget", "args": {"id": mid, "reason": "undo of remember"}}),
            f"memory:{mid}",
        )

    return {
        "payload": payload,
        "target": "memory",
        "decision": "tell" if trust != "external" else "silent",
        "run": run,
    }


def _plan_update(desk, ctx, person, a):
    if a.undo is not None:
        if ctx.origin != "undo":
            raise _refused("not allowed")
        return _plan_undo(desk, ctx, person, a.undo)
    _owner_only(ctx, "change what is remembered")
    if a.text is None and a.subject is None and a.aliases is None:
        raise _refused("nothing to change: give text, subject or aliases")
    d = _target(desk, ctx, person, a)
    try:
        if a.text is not None:
            check_text(a.text)
        if a.subject is not None:
            check_subject(a.subject)
        if a.aliases is not None:
            check_aliases(a.aliases)
    except MemoryError as e:
        raise _refused(str(e)) from None
    _no_trust_raise(ctx, d, "change")
    trust, _, _ = origin_trust(ctx)
    if ctx.origin not in TAP_ORIGINS and d.get("trust") not in ("stated", "confirmed"):
        trust = None  # a session's correction keeps the row's trust (never raised by a session)
    actor = _created_by(desk, ctx, person)
    payload = {
        "id": int(d["memory_id"]),
        "text_sha256": sha(_key(a.text)) if a.text else None,
        "subject_sha256": sha(_key(a.subject)) if a.subject else None,
        "aliases": len(a.aliases or []),
    }

    def run():
        try:
            nid = update(
                desk.db,
                person,
                ctx.scope,
                int(d["memory_id"]),
                actor=actor,
                origin=ctx.origin,
                text=a.text,
                subject=a.subject,
                aliases=a.aliases,
                reason=a.reason,
                trust=trust,
            )
        except MemoryError as e:
            raise _refused(str(e)) from None
        new = _row(desk.db, person, ctx.scope, nid)
        return (
            f"Changed: {new['text']}",
            {"memory_id": nid, "supersedes": int(d["memory_id"])},
            {"op": "memory_update", "args": {"undo": {"revert": nid}}},
            f"memory:{nid}",
        )

    return {"payload": payload, "target": f"memory:{d['memory_id']}", "decision": "tell", "run": run}


def _plan_forget(desk, ctx, person, a):
    _owner_only(ctx, "forget what is remembered")
    actor = _created_by(desk, ctx, person)
    if a.about is not None or a.ids is not None:
        if a.ids is not None:
            if ctx.origin != "command":  # only Telegram's confirm button names ids
                raise _refused("not allowed")
            items = [
                as_dict(r)
                for i in a.ids[:MAX_FORGET_ALL]
                if (r := _row(desk.db, person, ctx.scope, i)) and r["status"] in ("active", "pending")
            ]
            what = "these items"
        else:
            items = about(desk.db, person, ctx.scope, a.about)
            what = a.about
        if not items:
            raise _refused(f"nothing remembered about {what!r}")
        if len(items) > MAX_FORGET_ALL:
            raise _refused(f"{len(items)} items about {what!r}; too many at once")
        ids = sorted(int(d["memory_id"]) for d in items)
        payload = {"about_sha256": sha(_key(a.about)) if a.about else None, "ids": ids}
        if a.about is not None:  # design 2.4: the only "are you sure" (one confirm button)
            desk._approve_or_raise(
                ctx,
                "memory_forget",
                payload,
                [f"it forgets {len(ids)} remembered item{_s(ids)} about {a.about[:60]!r}"],
                f"forget everything about {a.about[:60]!r}",
            )

        def run_all():
            snaps = [snapshot(desk.db, person, ctx.scope, i) for i in ids]
            done = [
                s
                for s in snaps
                if s
                and forget(
                    desk.db,
                    person,
                    ctx.scope,
                    s["memory_id"],
                    actor=actor,
                    origin=ctx.origin,
                    reason=a.reason or "forget all",
                )
            ]
            # review round 1 (finding 2): "everything about X" also blanks the expired and
            # superseded rows about it (no [Undo] for those: they were history already)
            names = [a.about] if a.about is not None else sorted({str(d["subject"]) for d in items})
            dormant = {
                int(d["memory_id"]): d
                for n in names
                for d in about(desk.db, person, ctx.scope, n, statuses=DORMANT)
                if d.get("text")
            }
            for i in sorted(dormant)[: MAX_FORGET_ALL * 2]:
                forget(desk.db, person, ctx.scope, i, actor=actor, origin=ctx.origin, reason="forget all")
            return (
                f"Forgot {len(done)} item{'s' if len(done) != 1 else ''}.",
                {"forgotten": [s["memory_id"] for s in done]},
                {"op": "memory_update", "args": {"undo": {"restore": done}}} if done else None,
                f"memory:{ids[0]}",
            )

        return {"payload": payload, "target": "memory", "decision": "tell", "run": run_all}

    d = _target(desk, ctx, person, a)
    mid = int(d["memory_id"])
    payload = {"id": mid}

    def run():
        snap = snapshot(desk.db, person, ctx.scope, mid)
        if snap is None or not forget(
            desk.db, person, ctx.scope, mid, actor=actor, origin=ctx.origin, reason=a.reason
        ):
            raise _refused(f"no memory {mid}")
        verb = "Rejected" if snap["status"] == "pending" else "Forgot"
        return (
            f"{verb} memory {mid} ({d['subject']}).",
            {"memory_id": mid},
            {"op": "memory_update", "args": {"undo": {"restore": [snap]}}},
            f"memory:{mid}",
        )

    return {"payload": payload, "target": f"memory:{mid}", "decision": "tell", "run": run}


def _plan_confirm(desk, ctx, person, a):
    _owner_only(ctx, "confirm what is remembered")
    d = _target(desk, ctx, person, a)
    _no_trust_raise(ctx, d, "confirm")
    if ctx.origin not in TAP_ORIGINS and d.get("trust") not in ("stated", "confirmed"):
        raise _refused("only Owner's own tap can confirm a learned item")  # would raise its trust
    mid = int(d["memory_id"])
    actor = _created_by(desk, ctx, person)
    prev = {"trust": d["trust"], "status": d["status"], "confidence": d["confidence"]}

    def run():
        if not confirm(desk.db, person, ctx.scope, mid, actor=actor, origin=ctx.origin):
            raise _refused(f"no memory {mid}")
        return (
            f"Confirmed: {d['text']}",
            {"memory_id": mid},
            {"op": "memory_update", "args": {"undo": {"unconfirm": mid, "prev": prev}}},
            f"memory:{mid}",
        )

    return {"payload": {"id": mid}, "target": f"memory:{mid}", "decision": "tell", "run": run}


def _plan_undo(desk, ctx, person, spec: dict):
    """[Undo] of a memory op (EngineDesk.undo, origin 'undo'): restore, revert or unconfirm."""
    actor = _created_by(desk, ctx, person)

    def run():
        if "restore" in spec:
            snaps = [s for s in spec.get("restore") or [] if isinstance(s, dict) and s.get("memory_id")]
            n = sum(1 for s in snaps if restore(desk.db, person, ctx.scope, s, actor=actor, origin="undo"))
            if not n:
                raise _refused("nothing to restore")
            return (
                f"Restored {n} item{'s' if n != 1 else ''}.",
                {"restored": n},
                None,
                f"memory:{snaps[0]['memory_id']}",
            )
        if "revert" in spec:
            nid = int(spec["revert"])
            if not revert(desk.db, person, ctx.scope, nid, actor=actor, origin="undo"):
                raise _refused("that change cannot be undone any more")
            return "Back to the earlier line.", {"memory_id": nid}, None, f"memory:{nid}"
        if "unconfirm" in spec:
            mid = int(spec["unconfirm"])
            if not unconfirm(
                desk.db, person, ctx.scope, mid, spec.get("prev") or {}, actor=actor, origin="undo"
            ):
                raise _refused("that change cannot be undone any more")
            return "Not confirmed any more.", {"memory_id": mid}, None, f"memory:{mid}"
        raise _refused("unknown undo")

    return {"payload": {"undo": sorted(spec)}, "target": "memory", "decision": "tell", "run": run}
