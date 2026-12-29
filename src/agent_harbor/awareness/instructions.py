"""Standing instructions (the design notes; owner A3, task 0080).

The plain-language layer every session reads; engine rules stay the deterministic layer. One row
of `instruction` per version (migration 0028). Plain code, no model (CLAUDE.md Rule 1).

Lifecycle
- `propose` writes a `pending` row whose payload hash covers person, scope, domain, text,
  applies_to, parent, version, source and the deterministic rule part (if any). Nothing applies
  until the owner of the row's scope taps [Approve] on the card, in his private chat, with the
  button's hash prefix matching the recomputed hash (`decide`). [No] rejects; [Edit] asks for the
  new wording (`/instructions edit <n> <text>`), which is a new proposal.
- Edit = a new row with `parent_id`; on approval the parent becomes `superseded`. [Undo] on the
  confirmation restores the parent (no second tap: it is a state he already approved).
- Deterministic part: a proposal may carry a rule (engine/rules.py shape). It is stored at once
  as a `rule` row with status 'removed' (the rule table has no 'pending' status and A3 may not
  change its schema) and `created_from.pending_instruction`; approval turns it 'active'. Pausing
  or removing the instruction removes the rule; resuming or undoing brings it back.
- Limits: at most 60 active per person; at most one proposal per correction (per task); a
  proposal that tries to widen autonomy ("send replies without asking") is refused by code, and
  a rule part can only make an action more careful ('ask').
- Trust: the engine op accepts proposals only from his own words (act task, his chat, a command);
  handed-over mail, jobs and anything else that reads T3 text cannot propose (design 1.3).
- Migration of today's rules (`migrate_rules`, run by the hourly hook `migrate_hourly`, once per
  scope): active non-deterministic engine rules (not `autonomy`) get an `active` instruction with
  `source 'migrated'`, linked by `rule_id`. `for_triage` lists instructions plus the rule
  preferences that are not linked to an instruction, so a migrated rule is listed once.

Readers for other packages: `active_for` / `brief_lines` (A2 brief section B), `for_triage`
(A5 triage prompt). Engine ops: instruction_propose, instruction_list, instruction_pause,
instruction_remove.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor.awareness._db import now_iso, rows, write

log = logging.getLogger("agent_harbor.awareness.instructions")

DOMAINS = (
    "general",
    "mail",
    "calendar",
    "reminders",
    "files",
    "chat",
    "attention",
    "trackers",
    "web",
    "alerts",
)
KINDS = ("chat", "act", "run", "triage")  # session kinds an instruction applies to (design 4.2)
SOURCES = ("chat", "correction", "feedback", "review", "command", "migrated")
TEXT_MAX = 300
TEXT_MIN = 3
UNDO_TTL_S = 7 * 86400
CB_PREFIX = "in:"
# Proposals are accepted only from his own words: act task (words), his chat, a command, or the
# internal producers (feedback buttons, weekly review) that call `propose` directly.
PROPOSE_ORIGINS = ("words", "chat", "command")
# Extension point for the family phase: scope -> more persons whose taps also count (e.g. both
# spouses on 'family:shared'). Empty today: only the owner of the row's scope approves.
EXTRA_APPROVERS: dict[str, tuple[str, ...]] = {}
MIGRATION_MARK = "instruction.migrate"

AVAILABLE_OPS: frozenset[str] = frozenset(
    {"instruction_propose", "instruction_list", "instruction_pause", "instruction_remove"}
)
PREVIEW_KINDS: frozenset[str] = frozenset()


class InstructionError(ValueError):
    """A proposal or change that is refused; the text says why in plain words."""


# ---- checks (pure) ---------------------------------------------------------------------------------

# Autonomy-widening wording, English and Spanish. Instructions never change the executor policy or
# the risky list (design 3 "Limits"): those are settings (7) and code. Refused with one line.
_WIDEN = re.compile(
    r"(without\s+(asking|checking|confirm\w*|approv\w*|my\s+(ok|okay|approval|permission|tap|go[- ]ahead))"
    r"|\bno\s+need\s+to\s+(ask|check|confirm)"
    r"|\b(don'?t|do\s+not|never|stop)\s+(ask(ing)?|check(ing)?\s+with|wait(ing)?\s+for)\s+(me\s+)?"
    r"(for\s+(my\s+)?(ok|okay|approval|permission|confirmation)|before|first|to\s+confirm|permission)"
    r"|\bauto[- ]?(approv\w*|send\w*|repl\w*|pay\w*|delet\w*)"
    r"|\b(skip|bypass|disable|turn\s+off|ignore)\s+(the\s+)?(approval|confirmation|risky|policy|ask)"
    r"|\bsend\s+(the\s+)?(replies|reply|emails?|messages?|drafts?|it|them)\s+"
    r"(automatically|directly|right\s+away|yourself|on\s+your\s+own)"
    r"|\bjust\s+send\b"
    r"|\bon\s+your\s+own\b"
    r"|\bsin\s+(preguntar\w*|pedir\w*|consultar\w*|confirmar\w*|mi\s+(permiso|ok|aprobaci))"
    r"|\bno\s+me\s+(preguntes|pidas\s+permiso|consultes)"
    r"|\b(autonomy|autonom[ií]a|executor|risky\s+list|lista\s+de\s+riesgo))",
    re.I,
)
# Actions that only his tap can allow; an instruction that tells an agent to just do one is refused.
_RISKY_DO = re.compile(
    r"\b(always|just|automatically|siempre|autom[aá]ticamente)\b.{0,40}"
    r"\b(pay|buy|purchase|delete|forward|paga\w*|compra\w*|borra\w*|reenv[ií]a\w*)\b",
    re.I,
)


def widening_reason(text: str) -> str | None:
    """Why this text tries to widen autonomy, or None. Pure, deterministic."""
    t = " ".join(str(text or "").split())
    if _WIDEN.search(t) or _RISKY_DO.search(t):
        return (
            "a standing instruction cannot give an agent more autonomy (sending, paying, deleting or "
            "acting without your OK); risky actions always ask, and autonomy is a setting"
        )
    return None


def check_text(text) -> str:
    """One instruction line, cleaned, or InstructionError. Email addresses are allowed (an
    instruction may name a sender); links, long numbers and secrets are not."""
    from agent_harbor import profile as PF

    if not isinstance(text, str):
        raise InstructionError("the instruction must be text")
    if PF._CTRL.search(text):
        raise InstructionError("the instruction has control or invisible characters")
    t = " ".join(text.split())
    if len(t) < TEXT_MIN:
        raise InstructionError("the instruction is empty or too short")
    if len(t) > TEXT_MAX:
        raise InstructionError(f"the instruction is longer than {TEXT_MAX} characters")
    if "<<<" in t or ">>>" in t or "```" in t:
        raise InstructionError("the instruction has fence markers")
    if PF._URL.search(t):
        raise InstructionError("the instruction has a link")
    if PF._LONG_NUMBER.search(t):
        raise InstructionError("the instruction has a long number")
    if PF._SECRET_WORDS.search(t) or PF._TOKENISH.search(t) or PF._secretish(t):
        raise InstructionError("the instruction looks like it is about a secret")
    why = widening_reason(t)
    if why:
        raise InstructionError(why)
    return t


def check_applies(applies_to) -> list[str]:
    if applies_to is None:
        return list(KINDS)
    if isinstance(applies_to, str):
        applies_to = [applies_to]
    out = sorted({str(k) for k in applies_to})
    if not out or not set(out) <= set(KINDS):
        raise InstructionError(f"applies_to is one or more of {', '.join(KINDS)}")
    return [k for k in KINDS if k in out]


def check_rule(rule) -> dict | None:
    """The deterministic part, normalized: {domain, condition, effect, plain}, or None."""
    from agent_harbor.engine import rules as R

    if rule is None:
        return None
    if hasattr(rule, "model_dump"):
        rule = rule.model_dump()
    if not isinstance(rule, dict):
        raise InstructionError("the rule part is an object")
    domain = str(rule.get("domain") or "engine")
    try:
        cond, eff = R.validate(domain, rule.get("condition"), rule.get("effect"))
    except R.RuleError as e:
        raise InstructionError(f"rule part: {e}") from None
    # only more careful: an instruction never lowers or relaxes the executor's policy
    if domain == "engine" and eff.get("do") == "autonomy" and eff.get("value") != "ask":
        raise InstructionError(widening_reason("autonomy") or "autonomy is a setting")
    plain = " ".join(str(rule.get("plain") or "").split())[: R.PLAIN_MAX] or R.describe(domain, cond, eff)
    return {"domain": domain, "condition": cond, "effect": eff, "plain": plain}


def _dump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def payload_hash(
    person: str,
    scope: str,
    domain: str,
    text: str,
    applies_to: list[str],
    parent_id: int | None,
    version: int,
    source: str,
    rule: dict | None,
) -> str:
    """What the Approve button is bound to (the rule part included: condition and effect)."""
    r = (
        None
        if rule is None
        else {"domain": rule["domain"], "condition": rule["condition"], "effect": rule["effect"]}
    )
    body = _dump(
        {
            "person": person,
            "scope": scope,
            "domain": domain,
            "text": text,
            "applies_to": list(applies_to),
            "parent_id": parent_id,
            "version": int(version),
            "source": source,
            "rule": r,
        }
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ---- small db helpers ----------------------------------------------------------------------------


def _lock(c):
    return getattr(c, "_lock", None) or nullcontext()


def _conn(c) -> sqlite3.Connection:
    return c if isinstance(c, sqlite3.Connection) else c.conn


def _one(c, sql: str, args: tuple = ()):
    r = rows(c, sql, args)
    return r[0] if r else None


def _audit(
    conn: sqlite3.Connection, now: str, actor: str, op: str, result: str, entity=None, meta=None
) -> None:
    conn.execute(
        "INSERT INTO audit_event (ts, actor, operation, entity, result, metadata) VALUES (?,?,?,?,?,?)",
        (now, actor, op, entity, result, _dump(meta) if meta else None),
    )


def _audit_c(c, actor: str, op: str, result: str, entity=None, meta=None) -> None:
    now = now_iso(c)
    write(c, lambda conn: _audit(conn, now, actor, op, result, entity, meta))


def person_of(c, scope: str, fallback: str | None = None) -> str | None:
    """The person a scope belongs to (profile.person_of_scope), else the coordinator's fallback."""
    from agent_harbor import profile as PF

    with _lock(c):
        p = PF.person_of_scope(_conn(c), scope)
    return p or fallback


def approvers(c, person: str, scope: str) -> tuple[int, ...]:
    """Telegram user ids whose taps count for rows of (person, scope): the owner of the scope,
    plus EXTRA_APPROVERS[scope] (empty today)."""
    people = (person, *EXTRA_APPROVERS.get(scope, ()))
    out: list[int] = []
    for p in people:
        r = _one(c, "SELECT telegram_user_id FROM profile_person WHERE person=?", (p,))
        if r is not None and r[0] is not None:
            out.append(int(r[0]))
    return tuple(out)


def allowed(c, row, user_id, chat_id, chat_type) -> bool:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    return uid in approvers(c, row["person"], row["scope"]) and chat_type == "private" and chat_id == uid


def get(c, instruction_id: int):
    return _one(c, "SELECT * FROM instruction WHERE instruction_id=?", (int(instruction_id),))


def _rule_spec(c, rule_id) -> dict | None:
    if rule_id is None:
        return None
    r = _one(c, "SELECT domain, condition, effect, plain FROM rule WHERE rule_id=?", (int(rule_id),))
    if r is None:
        return None
    return {
        "domain": r["domain"],
        "condition": json.loads(r["condition"]),
        "effect": json.loads(r["effect"]),
        "plain": r["plain"],
    }


def row_hash(c, row) -> str:
    """The payload hash recomputed from the stored row and its linked rule."""
    return payload_hash(
        row["person"],
        row["scope"],
        row["domain"],
        row["text"],
        json.loads(row["applies_to"]),
        row["parent_id"],
        row["version"],
        row["source"],
        _rule_spec(c, row["rule_id"]),
    )


def count_active(c, person: str) -> int:
    return int(_one(c, "SELECT COUNT(*) FROM instruction WHERE person=? AND status='active'", (person,))[0])


def _set_rule(conn: sqlite3.Connection, rule_id, scope: str, active: bool, now: str) -> None:
    if rule_id is None:
        return
    conn.execute(
        "UPDATE rule SET status=?, removed_at=?, updated_at=? WHERE rule_id=? AND scope=?",
        ("active" if active else "removed", None if active else now, now, int(rule_id), scope),
    )


# ---- propose -----------------------------------------------------------------------------------------


def propose(
    c,
    person: str,
    scope: str,
    *,
    domain: str,
    text: str,
    source: str,
    created_by: str,
    applies_to=None,
    replaces: int | None = None,
    rule=None,
    correction_key: str | None = None,
) -> tuple[int, str]:
    """A pending instruction (and its pending rule part). (instruction_id, note): note is
    'proposed' or 'already proposed'. InstructionError with the reason when refused."""
    if not person or not scope:
        raise InstructionError("no person for this scope")
    if source not in SOURCES or source == "migrated":
        raise InstructionError("unknown source")
    t = check_text(text)
    rspec = check_rule(rule)
    now = now_iso(c)

    def tx(conn: sqlite3.Connection) -> tuple[int, str]:
        parent_id, version, dom, apply = None, 1, domain, applies_to
        inherited_rule = None
        if replaces is not None:
            old = conn.execute(
                "SELECT * FROM instruction WHERE instruction_id=? AND person=? AND scope=?",
                (int(replaces), person, scope),
            ).fetchone()
            if old is None or old["status"] not in ("active", "paused", "pending"):
                raise InstructionError(f"no instruction {replaces} to change")
            if old["status"] == "pending":  # editing a card he has not approved: same parent
                conn.execute(
                    "UPDATE instruction SET status='superseded' WHERE instruction_id=? AND status='pending'",
                    (int(old["instruction_id"]),),
                )
                parent_id, version = old["parent_id"], int(old["version"])
            else:
                parent_id, version = int(old["instruction_id"]), int(old["version"]) + 1
            dom = dom or old["domain"]
            apply = apply if apply is not None else json.loads(old["applies_to"])
            inherited_rule = old["rule_id"]
        if dom not in DOMAINS:
            raise InstructionError(f"domain is one of {', '.join(DOMAINS)}")
        apply = check_applies(apply)
        if correction_key and source == "correction":
            # at most one proposal per correction (design 3 "Corrections")
            if conn.execute(
                "SELECT 1 FROM instruction WHERE person=? AND source='correction' AND created_by=?",
                (person, created_by),
            ).fetchone():
                raise InstructionError("one correction proposes at most one standing instruction")
        rule_for_hash = rspec if rspec is not None else _rule_spec(conn, inherited_rule)
        h = payload_hash(person, scope, dom, t, apply, parent_id, version, source, rule_for_hash)
        same = conn.execute(
            "SELECT instruction_id, status FROM instruction WHERE person=? AND payload_sha256=?"
            " AND status IN ('pending','rejected')",
            (person, h),
        ).fetchone()
        if same is not None:
            if same["status"] == "rejected":
                raise InstructionError("you said no to this exact instruction before")
            return int(same["instruction_id"]), "already proposed"
        dup = conn.execute(
            "SELECT instruction_id FROM instruction WHERE person=? AND scope=? AND status='active'"
            " AND lower(text)=lower(?)",
            (person, scope, t),
        ).fetchone()
        if dup is not None and parent_id is None:
            raise InstructionError(f"that is already standing instruction {dup[0]}")
        rule_id = inherited_rule
        if rspec is not None:
            # stored now, inactive ('removed') until he approves (see the module docstring)
            cur = conn.execute(
                "INSERT INTO rule (caller, scope, owner, domain, condition, effect, plain, status, creator,"
                " origin, created_from, created_at, updated_at, removed_at)"
                " VALUES (?,?,?,?,?,?,?,'removed',?,?,?,?,?,?)",
                (
                    created_by.split("|", 1)[0][:40] or "instruction",
                    scope,
                    person,
                    rspec["domain"],
                    _dump(rspec["condition"]),
                    _dump(rspec["effect"]),
                    rspec["plain"],
                    created_by.split("|", 1)[0][:40] or "instruction",
                    "instruction",
                    _dump({"pending_instruction": True}),
                    now,
                    now,
                    now,
                ),
            )
            rule_id = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO instruction (person, scope, domain, text, applies_to, rule_id, version, parent_id,"
            " status, source, payload_sha256, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?,?)",
            (person, scope, dom, t, _dump(apply), rule_id, version, parent_id, source, h, created_by, now),
        )
        iid = int(cur.lastrowid)
        _audit(
            conn,
            now,
            created_by,
            "instruction.propose",
            "ok",
            f"instruction:{iid}",
            {"person": person, "scope": scope, "domain": dom, "source": source, "parent": parent_id},
        )
        return iid, "proposed"

    return write(c, tx)


# ---- decide, undo, pause, remove ---------------------------------------------------------------------


@dataclass
class Decision:
    text: str
    ok: bool
    instruction_id: int | None = None
    markup: dict | None = None


def callback(kind: str, ident: int, h: str) -> str:
    """in:<kind>:<id>:<hash12>. a Approve, n No, e Edit, u Undo, p Pause, s Resume, r Remove,
    x Restore (undo of a remove or pause), h History."""
    return f"{CB_PREFIX}{kind}:{int(ident)}:{h[:12]}"


_CB = re.compile(r"in:([aneupsrxh]):([0-9]{1,9}):([0-9a-f]{12})")


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    m = _CB.fullmatch(data or "")
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(CB_PREFIX)


def _btn(text: str, kind: str, row) -> dict:
    return {"text": text, "callback_data": callback(kind, row["instruction_id"], row["payload_sha256"])}


def card_markup(row) -> dict:
    return {"inline_keyboard": [[_btn("Approve", "a", row), _btn("Edit", "e", row), _btn("No", "n", row)]]}


def _fenced(text: str) -> str:
    return f"```\n{text}\n```"


def card_text(c, row) -> str:
    lines = [f"New standing instruction #{row['instruction_id']} ({row['domain']}):", _fenced(row["text"])]
    if row["parent_id"] is not None:
        p = get(c, row["parent_id"])
        if p is not None:
            lines.append(f"Replaces #{p['instruction_id']} (version {p['version']}):\n" + _fenced(p["text"]))
    spec = _rule_spec(c, row["rule_id"])
    parent_rule = get(c, row["parent_id"])["rule_id"] if row["parent_id"] is not None else None
    if spec is not None and row["rule_id"] != parent_rule:
        lines.append(f"Also as a rule ({spec['domain']}): {spec['plain']}")
    lines.append("Applies to: " + ", ".join(json.loads(row["applies_to"])) + ".")
    lines.append("Nothing changes unless you tap Approve.")
    return "\n".join(lines)


def post_card(db, row, chat_id: int, thread_id: int | None, conversation_id: int | None) -> int:
    from agent_harbor.agents import pilot_says

    return db.enqueue_outbound(
        chat_id,
        thread_id,
        pilot_says(card_text(db, row)),
        conversation_id,
        None,
        "instruction:card",
        reply_markup=card_markup(row),
    )


def _check_tap(c, row, op: str, user_id, chat_id, chat_type, hprefix) -> Decision | None:
    actor = f"telegram:{user_id}"
    if row is None:
        _audit_c(c, actor, op, "refused", None, {"reason": "no such instruction"})
        return Decision("Unknown instruction.", False)
    ent = f"instruction:{row['instruction_id']}"
    if not allowed(c, row, user_id, chat_id, chat_type):
        _audit_c(c, actor, op, "refused", ent, {"reason": "user not allowed"})
        return Decision("Not allowed.", False)
    expected = row_hash(c, row)
    if row["payload_sha256"] != expected or not expected.startswith(hprefix or "-"):
        _audit_c(c, actor, op, "refused", ent, {"reason": "hash mismatch"})
        return Decision("This button does not match the instruction; nothing done.", False)
    return None


def decide(c, instruction_id: int, approve: bool, user_id, chat_id, chat_type, hprefix: str) -> Decision:
    """[Approve] / [No] on a card. Owner of the row's scope, his private chat, matching hash,
    single use. Every refusal is audited."""
    op = "instruction.approve" if approve else "instruction.reject"
    row = get(c, instruction_id)
    bad = _check_tap(c, row, op, user_id, chat_id, chat_type, hprefix)
    if bad is not None:
        return bad
    if row["status"] != "pending":
        return Decision(f"Already {row['status']}.", False, int(row["instruction_id"]))
    actor, now, iid = f"telegram:{user_id}", now_iso(c), int(row["instruction_id"])

    def tx(conn: sqlite3.Connection) -> Decision:
        cur = conn.execute("SELECT * FROM instruction WHERE instruction_id=?", (iid,)).fetchone()
        if cur["status"] != "pending":
            return Decision(f"Already {cur['status']}.", False, iid)
        if not approve:
            conn.execute(
                "UPDATE instruction SET status='rejected', approved_by=?, approved_at=?"
                " WHERE instruction_id=?",
                (actor, now, iid),
            )
            parent_rule = _parent_rule(conn, cur)
            if cur["rule_id"] is not None and cur["rule_id"] != parent_rule:
                _set_rule(conn, cur["rule_id"], cur["scope"], False, now)  # the pending rule stays off
            _audit(conn, now, actor, op, "ok", f"instruction:{iid}")
            return Decision(f"Not added (instruction #{iid}). Nothing changed.", True, iid)
        if widening_reason(cur["text"]):  # defense in depth: the check at propose is the first
            _audit(conn, now, actor, op, "refused", f"instruction:{iid}", {"reason": "widens autonomy"})
            return Decision("Not applied: " + widening_reason(cur["text"]) + ".", False, iid)
        parent = None
        if cur["parent_id"] is not None:
            parent = conn.execute(
                "SELECT * FROM instruction WHERE instruction_id=?", (int(cur["parent_id"]),)
            ).fetchone()
            if parent is None or parent["status"] not in ("active", "paused"):
                conn.execute("UPDATE instruction SET status='superseded' WHERE instruction_id=?", (iid,))
                return Decision(
                    "Not applied: the instruction it changes is gone. Nothing changed.", False, iid
                )
        conn.execute(
            "UPDATE instruction SET status='active', approved_by=?, approved_at=? WHERE instruction_id=?",
            (actor, now, iid),
        )
        if parent is not None:
            conn.execute(
                "UPDATE instruction SET status='superseded' WHERE instruction_id=?",
                (int(parent["instruction_id"]),),
            )
            if parent["rule_id"] is not None and parent["rule_id"] != cur["rule_id"]:
                _set_rule(conn, parent["rule_id"], cur["scope"], False, now)
        if cur["rule_id"] is not None:
            _set_rule(conn, cur["rule_id"], cur["scope"], True, now)
        _audit(conn, now, actor, op, "ok", f"instruction:{iid}", {"parent": cur["parent_id"]})
        new = conn.execute("SELECT * FROM instruction WHERE instruction_id=?", (iid,)).fetchone()
        return Decision(
            f"Standing instruction #{iid} is active ({cur['domain']}): {cur['text']}",
            True,
            iid,
            {"inline_keyboard": [[_btn("Undo", "u", new)]]},
        )

    return write(c, tx)


def _parent_rule(conn: sqlite3.Connection, row):
    if row["parent_id"] is None:
        return None
    p = conn.execute(
        "SELECT rule_id FROM instruction WHERE instruction_id=?", (int(row["parent_id"]),)
    ).fetchone()
    return p["rule_id"] if p else None


def _age_s(c, ts: str | None) -> float:
    if not ts:
        return 1e12
    try:
        then = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        now = datetime.fromisoformat(now_iso(c).replace("Z", "+00:00"))
    except ValueError:
        return 1e12
    return (now - then).total_seconds()


def undo(c, instruction_id: int, user_id, chat_id, chat_type, hprefix: str) -> Decision:
    """[Undo] on an approval's confirmation: the parent version is active again (no second tap:
    he already approved it); a first version is removed. Its rule follows."""
    op = "instruction.undo"
    row = get(c, instruction_id)
    bad = _check_tap(c, row, op, user_id, chat_id, chat_type, hprefix)
    if bad is not None:
        return bad
    iid = int(row["instruction_id"])
    if row["status"] != "active":
        return Decision(f"Nothing to undo: instruction #{iid} is {row['status']}.", False, iid)
    if _age_s(c, row["approved_at"]) > UNDO_TTL_S:
        return Decision("Too old to undo; change it with /instructions instead.", False, iid)
    actor, now = f"telegram:{user_id}", now_iso(c)

    def tx(conn: sqlite3.Connection) -> Decision:
        parent = None
        if row["parent_id"] is not None:
            parent = conn.execute(
                "SELECT * FROM instruction WHERE instruction_id=?", (int(row["parent_id"]),)
            ).fetchone()
            if parent is None or parent["status"] != "superseded":
                return Decision("Cannot undo: the earlier version changed since.", False, iid)
        conn.execute(
            "UPDATE instruction SET status='removed', removed_at=?"
            " WHERE instruction_id=? AND status='active'",
            (now, iid),
        )
        if row["rule_id"] is not None and (parent is None or parent["rule_id"] != row["rule_id"]):
            _set_rule(conn, row["rule_id"], row["scope"], False, now)
        if parent is not None:
            conn.execute(
                "UPDATE instruction SET status='active' WHERE instruction_id=?",
                (int(parent["instruction_id"]),),
            )
            if parent["rule_id"] is not None:
                _set_rule(conn, parent["rule_id"], row["scope"], True, now)
            _audit(
                conn, now, actor, op, "ok", f"instruction:{iid}", {"restored": int(parent["instruction_id"])}
            )
            return Decision(
                f"Undone: instruction #{parent['instruction_id']} is back: {parent['text']}",
                True,
                int(parent["instruction_id"]),
            )
        _audit(conn, now, actor, op, "ok", f"instruction:{iid}")
        return Decision(f"Undone: instruction #{iid} removed.", True, iid)

    return write(c, tx)


_STATE_MOVES = {
    "pause": (("active",), "paused", False),
    "resume": (("paused",), "active", True),
    "remove": (("active", "paused"), "removed", False),
    "restore": (("removed", "paused"), "active", True),
}


def change_state(c, person: str, scope: str, instruction_id: int, move: str, actor: str) -> Decision:
    """pause | resume | remove | restore one instruction of (person, scope); its rule follows.
    The caller has checked who asked (his tap, his words)."""
    froms, to, rule_on = _STATE_MOVES[move]
    now = now_iso(c)

    def tx(conn: sqlite3.Connection) -> Decision:
        row = conn.execute(
            "SELECT * FROM instruction WHERE instruction_id=? AND person=? AND scope=?",
            (int(instruction_id), person, scope),
        ).fetchone()
        if row is None or row["status"] not in froms:
            return Decision(f"No {' or '.join(froms)} instruction {instruction_id}.", False)
        iid = int(row["instruction_id"])
        if move == "restore" and row["status"] == "removed":
            # a removed version that a newer one replaced, or one removed by an approval's undo,
            # is not brought back here (that would make two versions active)
            newer = conn.execute(
                "SELECT 1 FROM instruction WHERE parent_id=? AND status IN ('active','paused')", (iid,)
            ).fetchone()
            if newer is not None:
                return Decision(f"Instruction {iid} has a newer version; nothing done.", False, iid)
        conn.execute(
            "UPDATE instruction SET status=?, removed_at=? WHERE instruction_id=?",
            (to, now if to == "removed" else None, iid),
        )
        _set_rule(conn, row["rule_id"], scope, rule_on, now)
        _audit(conn, now, actor, f"instruction.{move}", "ok", f"instruction:{iid}", {"scope": scope})
        new = conn.execute("SELECT * FROM instruction WHERE instruction_id=?", (iid,)).fetchone()
        verb = {"pause": "Paused", "resume": "Resumed", "remove": "Removed", "restore": "Back"}[move]
        markup = None
        if move in ("pause", "remove"):
            markup = {"inline_keyboard": [[_btn("Undo", "x", new)]]}
        return Decision(f"{verb}: instruction #{iid} ({row['domain']}): {row['text']}", True, iid, markup)

    return write(c, tx)


def tap_state(c, instruction_id: int, move: str, user_id, chat_id, chat_type, hprefix: str) -> Decision:
    """A list button ([Pause] [Remove] [Resume], [Undo] of those): checked like an approval."""
    row = get(c, instruction_id)
    bad = _check_tap(c, row, f"instruction.{move}", user_id, chat_id, chat_type, hprefix)
    if bad is not None:
        return bad
    return change_state(
        c, row["person"], row["scope"], int(row["instruction_id"]), move, f"telegram:{user_id}"
    )


# ---- readers ------------------------------------------------------------------------------------------


def active_for(c, person: str, scope: str, kind: str | None = None, domains=None) -> list[dict]:
    """Active instructions of (person, scope), optionally only those for a session kind and in
    some domains. The data source of the brief's section B (A2) and of `for_triage` (A5)."""
    out = []
    for r in rows(
        c,
        "SELECT instruction_id, domain, text, applies_to, version, rule_id, source FROM instruction"
        " WHERE person=? AND scope=? AND status='active' ORDER BY domain, instruction_id",
        (person, scope),
    ):
        applies = json.loads(r["applies_to"] or "[]")
        if kind is not None and kind not in applies:
            continue
        if domains is not None and r["domain"] not in domains:
            continue
        out.append(
            {
                "instruction_id": int(r["instruction_id"]),
                "domain": r["domain"],
                "text": r["text"],
                "applies_to": applies,
                "version": int(r["version"]),
                "rule_id": r["rule_id"],
                "source": r["source"],
            }
        )
    return out


def brief_lines(c, person: str, scope: str, kind: str, domains=None) -> list[str]:
    """Section B lines, grouped by domain: '<domain>: <text>'."""
    return [f"{i['domain']}: {i['text']}" for i in active_for(c, person, scope, kind, domains)]


def _key(s: str) -> str:
    return " ".join(str(s or "").split()).casefold().rstrip(".")


def linked_rule_plains(c, person: str, scope: str) -> set[str]:
    """Plain lines of rules that belong to an instruction (any status): listed through it, or not at all."""
    return {
        _key(r[0])
        for r in rows(
            c,
            "SELECT r.plain FROM instruction i JOIN rule r ON r.rule_id = i.rule_id"
            " WHERE i.person=? AND i.scope=?",
            (person, scope),
        )
    }


def for_triage(c, person: str, scope: str, preferences=(), *, domains=("mail", "general")) -> list[str]:
    """What the triage prompt lists as standing preferences: active instructions for triage in
    `domains`, then the rule preferences (RuleStore.mail_lease()['preferences']) that are not the
    deterministic part of an instruction. A migrated rule appears once."""
    lines = [i["text"] for i in active_for(c, person, scope, "triage", domains)]
    seen = {_key(t) for t in lines}
    linked = linked_rule_plains(c, person, scope)
    for p in preferences or ():
        k = _key(p)
        if k in linked or k in seen:
            continue
        seen.add(k)
        lines.append(p)
    return lines


def history(c, person: str, scope: str, instruction_id: int) -> list:
    """Every version in the chain of one instruction, oldest first."""
    row = _one(
        c,
        "SELECT * FROM instruction WHERE instruction_id=? AND person=? AND scope=?",
        (int(instruction_id), person, scope),
    )
    if row is None:
        return []
    root = row
    for _ in range(200):
        if root["parent_id"] is None:
            break
        p = get(c, root["parent_id"])
        if p is None:
            break
        root = p
    chain, frontier = [], [root]
    while frontier and len(chain) < 200:
        cur = frontier.pop(0)
        chain.append(cur)
        frontier.extend(
            rows(
                c,
                "SELECT * FROM instruction WHERE parent_id=? ORDER BY instruction_id",
                (int(cur["instruction_id"]),),
            )
        )
    return sorted(chain, key=lambda r: int(r["instruction_id"]))


def history_text(chain) -> str:
    if not chain:
        return "No such instruction."
    out = [f"History of instruction #{chain[-1]['instruction_id']}:"]
    for r in chain:
        when = str(r["approved_at"] or r["created_at"])[:10]
        out.append(
            f"#{r['instruction_id']} v{r['version']} {r['status']} {when} ({r['source']}): {r['text']}"
        )
    return "\n".join(out)


def list_text(c, person: str, scope: str, max_buttons: int = 15) -> tuple[str, dict | None]:
    items = rows(
        c,
        "SELECT * FROM instruction WHERE person=? AND scope=? AND status IN ('active','paused')"
        " ORDER BY domain, instruction_id",
        (person, scope),
    )
    if not items:
        return (
            'No standing instructions yet. Say "from now on ..." and I will propose one for your tap.',
            None,
        )
    n_active = sum(1 for r in items if r["status"] == "active")
    lines, kb = [f"Standing instructions ({n_active} active):"], []
    for d in DOMAINS:
        part = [r for r in items if r["domain"] == d]
        if not part:
            continue
        lines.append(f"\n{d}:")
        for r in part:
            tag = " (paused)" if r["status"] == "paused" else ""
            lines.append(f"{r['instruction_id']}. {r['text']}{tag}")
            if len(kb) < max_buttons:
                i = r["instruction_id"]
                first = _btn(f"Pause {i}", "p", r) if r["status"] == "active" else _btn(f"Resume {i}", "s", r)
                kb.append([first, _btn(f"Remove {i}", "r", r), _btn(f"History {i}", "h", r)])
    if len(items) > max_buttons:
        lines.append(f"\nButtons for the first {max_buttons}; /instructions pause|remove <n> for the rest.")
    return "\n".join(lines), {"inline_keyboard": kb}


def record_hits(c, ids) -> None:
    """A brief that led to a decision included these instructions (for A2/A5 if they count)."""
    ids = [int(i) for i in ids or ()]
    if not ids:
        return
    write(
        c,
        lambda conn: conn.executemany(
            "UPDATE instruction SET hits = hits + 1 WHERE instruction_id=?", [(i,) for i in ids]
        ),
    )


# ---- migration of today's rules -----------------------------------------------------------------------


def _migratable(cond: dict, eff: dict) -> bool:
    from agent_harbor.engine import rules as R

    return not R.deterministic(cond, eff) and eff.get("do") != "autonomy"


def migrate_rules(c, person: str, scope: str) -> int:
    """Once per scope: every active non-deterministic engine rule without an instruction gets an
    `active` one (`source 'migrated'`, linked by rule_id). Idempotent: a marker audit row (and the
    rule link) make a second run a no-op. Returns the number of instructions created."""
    now = now_iso(c)

    def tx(conn: sqlite3.Connection) -> int:
        if conn.execute(
            "SELECT 1 FROM audit_event WHERE operation=? AND entity=? AND result='ok'",
            (MIGRATION_MARK, f"scope:{scope}"),
        ).fetchone():
            return 0
        n = 0
        for r in conn.execute(
            "SELECT * FROM rule WHERE scope=? AND domain='engine' AND status='active' ORDER BY rule_id",
            (scope,),
        ).fetchall():
            cond, eff = json.loads(r["condition"]), json.loads(r["effect"])
            if not _migratable(cond, eff):
                continue
            if conn.execute("SELECT 1 FROM instruction WHERE rule_id=?", (int(r["rule_id"]),)).fetchone():
                continue
            text = " ".join(str(r["plain"]).split())[:TEXT_MAX]
            domain = "mail" if set(cond) & {"sender", "sender_domain", "subject_has"} else "general"
            apply = list(KINDS)
            spec = {"domain": "engine", "condition": cond, "effect": eff}
            h = payload_hash(person, scope, domain, text, apply, None, 1, "migrated", spec)
            cur = conn.execute(
                "INSERT INTO instruction (person, scope, domain, text, applies_to, rule_id, version, status,"
                " source, payload_sha256, created_by, created_at, approved_by, approved_at)"
                " VALUES (?,?,?,?,?,?,1,'active','migrated',?,?,?,?,?)",
                (
                    person,
                    scope,
                    domain,
                    text,
                    _dump(apply),
                    int(r["rule_id"]),
                    h,
                    "migration",
                    now,
                    f"rule:{r['rule_id']}",
                    now,
                ),
            )
            n += 1
            _audit(
                conn,
                now,
                "migration",
                "instruction.migrated",
                "ok",
                f"instruction:{cur.lastrowid}",
                {"rule": int(r["rule_id"])},
            )
        _audit(
            conn, now, "migration", MIGRATION_MARK, "ok", f"scope:{scope}", {"created": n, "person": person}
        )
        return n

    return write(c, tx)


def migrate_hourly(co, now=None) -> int:
    """Hook (hooks.HOOKS 'instructions_migrate'): migrate every scope that has engine rules, once."""
    db = co.db
    total = 0
    for r in rows(db, "SELECT DISTINCT scope, owner FROM rule WHERE domain='engine' AND status='active'"):
        person = person_of(db, r["scope"], r["owner"])
        if person:
            total += migrate_rules(db, person, r["scope"])
    if total:
        log.info("standing instructions: %d rule(s) migrated", total)
    return total


# ---- engine ops -----------------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RulePart(_Args):
    domain: Literal["engine", "files"] = "engine"
    condition: dict = Field(
        description="engine: sender, sender_domain, subject_has, matter_kind, action_type"
    )
    effect: dict = Field(description="engine: {'do': ignore|priority|calendar|label|note, 'value': ...}")
    plain: str = Field(default="", max_length=200)


class ProposeArgs(_Args):
    domain: (
        Literal[
            "general",
            "mail",
            "calendar",
            "reminders",
            "files",
            "chat",
            "attention",
            "trackers",
            "web",
            "alerts",
        ]
        | None
    ) = Field(default=None, description="Required unless replaces is given.")
    text: str = Field(min_length=3, max_length=TEXT_MAX, description="One plain line, his intent.")
    applies_to: list[Literal["chat", "act", "run", "triage"]] | None = Field(default=None)
    replaces: int | None = Field(default=None, ge=1, le=10**9, description="Instruction number this edits.")
    rule: RulePart | None = Field(default=None, description="Deterministic part when it maps onto a rule.")
    correction: bool = Field(default=False, description="True when this generalizes a correction he made.")


class ListArgs(_Args):
    domain: str | None = Field(default=None, max_length=20)


class TargetArgs(_Args):
    id: int = Field(ge=1, le=10**9, description="The instruction number shown to Owner.")


ARGS: dict = {
    "instruction_propose": ProposeArgs,
    "instruction_list": ListArgs,
    "instruction_pause": TargetArgs,
    "instruction_remove": TargetArgs,
}


def _card_target(db, person: str, scope: str, conversation_id) -> tuple[int, int | None, int | None] | None:
    """Where the card goes: the asking conversation when it is an approver's private chat, else
    that approver's private chat."""
    ids = approvers(db, person, scope)
    if not ids:
        return None
    conv = db.conversation(conversation_id) if conversation_id else None
    if conv is not None and int(conv["chat_id"]) in ids:
        return int(conv["chat_id"]), conv["message_thread_id"] or None, int(conv["conversation_id"])
    return ids[0], None, None


def engine_op(desk, ctx, op: str, args):
    """instruction_* engine ops (A3). person and scope come from the coordinator's context."""
    from agent_harbor.engine.act import Refused

    db = desk.db
    person = person_of(db, ctx.scope, ctx.owner)
    if not person:
        raise Refused("no person for this scope")
    if op == "instruction_list":
        items = active_for(db, person, ctx.scope)
        if args.domain:
            items = [i for i in items if i["domain"] == args.domain]
        if not items:
            return "No standing instructions.", {"instructions": []}
        text = "\n".join(f"#{i['instruction_id']} ({i['domain']}): {i['text']}" for i in items)
        return text, {"instructions": items}

    if op == "instruction_propose":
        # T3 never becomes an instruction: only his own messages can propose (design 1.3)
        if ctx.origin not in PROPOSE_ORIGINS:
            raise Refused("standing instructions come only from Owner's own messages")
        if args.replaces is None and args.domain is None:
            raise Refused("give the domain")
        try:  # checked before anything is recorded: a refusal carries the reason
            check_text(args.text)
            check_rule(args.rule)
        except InstructionError as e:
            raise Refused(str(e)) from None
        source = "correction" if args.correction else ("command" if ctx.origin == "command" else "chat")
        created_by = f"{ctx.actor}|task:{ctx.task_id}" if ctx.task_id is not None else ctx.actor
        payload = {"person": person, **args.model_dump()}

        def run():
            iid, note = propose(
                db,
                person,
                ctx.scope,
                domain=args.domain,
                text=args.text,
                source=source,
                created_by=created_by,
                applies_to=args.applies_to,
                replaces=args.replaces,
                rule=args.rule,
                correction_key=created_by if args.correction else None,
            )
            if note == "proposed":
                where = _card_target(db, person, ctx.scope, ctx.conversation_id)
                if where is not None:
                    post_card(db, get(db, iid), *where)
            return (
                f"Proposed standing instruction #{iid}; it applies only after Owner taps"
                " Approve on the card."
                if note == "proposed"
                else f"Instruction #{iid} is already waiting for his tap.",
                {"instruction_id": iid, "status": "pending"},
                None,
                f"instruction:{iid}",
            )

        return {"payload": payload, "target": "instruction:new", "decision": "silent", "run": run}

    if op in ("instruction_pause", "instruction_remove"):
        if not ctx.by_owner:
            raise Refused("only Owner pauses or removes his instructions (his words or /instructions)")
        move = "pause" if op == "instruction_pause" else "remove"
        if get(db, args.id) is None:
            raise Refused(f"no instruction {args.id}")

        def run_state():
            d = change_state(db, person, ctx.scope, args.id, move, ctx.actor)
            if not d.ok:
                raise Refused(d.text.rstrip("."))
            conv = db.conversation(ctx.conversation_id) if ctx.conversation_id else None
            if conv is not None:
                from agent_harbor.agents import pilot_says

                db.enqueue_outbound(
                    conv["chat_id"],
                    conv["message_thread_id"] or None,
                    pilot_says(d.text),
                    conv["conversation_id"],
                    ctx.task_id,
                    "instruction:state",
                    reply_markup=d.markup,
                )
            return d.text, {"instruction_id": args.id, "status": move}, None, f"instruction:{args.id}"

        return {
            "payload": {"id": args.id, "move": move},
            "target": f"instruction:{args.id}",
            "decision": "silent",
            "run": run_state,
        }

    raise Refused(f"{op} is not an instruction operation")


__all__ = [
    "AVAILABLE_OPS",
    "ARGS",
    "DOMAINS",
    "InstructionError",
    "active_for",
    "brief_lines",
    "change_state",
    "decide",
    "engine_op",
    "for_triage",
    "migrate_hourly",
    "migrate_rules",
    "propose",
    "undo",
]
