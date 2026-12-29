"""Corrections become rules: the one `rule` table (W22, task 0056; the design notes).

NIGHT_PLAN Q5 (binding): ONE `rule` table in agent.sqlite with a `domain` column (`engine`,
`files`, `alerts`) and one `/rules` command. Q6 (binding): the `alerts` domain exists in the table
but nothing executes it (design only, PA 4.5); adding an alert rule is refused.

Who writes rules (always through RuleStore.add, so validation and the audit row are one path):
- the engine tool `rule_add` (EngineDesk, engine/act.py): the owner's words through an act task, or
  Shelly when he corrects her; one Pilot line with [Undo] (decision 15, no confirmation);
- the file card's [Always] button (gateway/files_topic.py through coordinator/rule_requests.py,
  `DbRuleSink`), and requests left in `<home>/spool/rules-pending/` by older code or by a failed
  insert (`drain_spool`, idempotent by `request_id`).

What rules do (and what they never do):
- `files`: harbor-files reads them read-only (agent_harbor.files.rules.AgentDbRules) before using a
  model verdict. The category / subject a rule gives is validated by the core exactly like a model
  verdict; a rule never chooses a path.
- `engine`: `ignore` rules on sender / sender domain / subject words are deterministic filters
  before triage (the mail probe, no model, no cost). Every other engine rule is a standing
  preference listed in the triage prompt. A rule never widens the executor's policy: the levels
  per action type are code (engine/executor.POLICY) and the coordinator rejects anything above
  them, so "send replies without asking" cannot be expressed (refused here) and could not work.
- Hit counts: files hits are counted by the coordinator when harbor-files reports a proposal made
  by a rule (`by: rule:<id>`); engine hits when the probe reports an email filtered by a rule.

CLAUDE.md Rule 1: nothing here starts a process or calls a model.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("agent_harbor.engine.rules")

DOMAINS = ("engine", "files", "alerts")
BUILT = ("engine", "files")  # Q6: alerts has no executor
FILES_CALLER = "pilot"  # the personal bot's harbor-files caller (coordinator.files_handoff)
PLAIN_MAX = 200

# engine domain
ENGINE_COND = ("sender", "sender_domain", "subject_has", "matter_kind", "action_type")
ENGINE_DO = ("ignore", "priority", "autonomy", "calendar", "label", "note")
PRIORITIES = ("low", "normal", "high", "urgent")
AUTONOMY = ("silent", "tell", "ask")
DETERMINISTIC = frozenset({"sender", "sender_domain", "subject_has"})  # an `ignore` on only these
# files domain
FILES_COND = ("caller", "ext", "name_like", "topic_id")
FILES_EFFECT = ("category", "subject", "tags")

_EMAIL = re.compile(r"^[a-z0-9._%+'-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}$")
_DOMAIN = re.compile(r"^(?=.{3,200}$)[a-z0-9-]+(\.[a-z0-9-]+)+$")
_WORD = re.compile(r"^[0-9a-záéíóúñü' -]{2,40}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_EXT = re.compile(r"^[a-z0-9]{1,10}$")
_LIKE = re.compile(r"^[^\x00-\x1f\x7f/]{1,80}$")  # any printable name text; '*' = any part


class RuleError(ValueError):
    """A rule that cannot be stored (bad shape, not allowed); the text is shown to the caller."""


def _executor_policy() -> dict[str, str]:
    from agent_harbor.engine.executor import POLICY

    return POLICY


# ---- validation (pure) ------------------------------------------------------------------------------


def _text(v, n: int, what: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise RuleError(f"{what} must be text")
    v = " ".join(v.split())
    if len(v) > n:
        raise RuleError(f"{what} is longer than {n} characters")
    return v


def _engine(cond: dict, eff: dict) -> tuple[dict, dict]:
    bad = set(cond) - set(ENGINE_COND)
    if bad:
        raise RuleError(f"unknown condition {sorted(bad)[0]!r} (allowed: {', '.join(ENGINE_COND)})")
    c: dict = {}
    if "sender" in cond:
        s = _text(cond["sender"], 254, "sender").lower()
        if not _EMAIL.match(s):
            raise RuleError("sender must be one email address")
        c["sender"] = s
    if "sender_domain" in cond:
        d = _text(cond["sender_domain"], 200, "sender_domain").lower().lstrip("@")
        if not _DOMAIN.match(d):
            raise RuleError("sender_domain must be a domain like insurer.com")
        c["sender_domain"] = d
    if "subject_has" in cond:
        raw = cond["subject_has"]
        words = [raw] if isinstance(raw, str) else raw
        if not isinstance(words, list) or not 1 <= len(words) <= 5:
            raise RuleError("subject_has must be 1 to 5 words or phrases")
        out = []
        for w in words:
            w = _text(w, 40, "subject word").lower()
            if not _WORD.match(w):
                raise RuleError(f"subject word {w[:20]!r} has characters that are not allowed")
            out.append(w)
        c["subject_has"] = out
    if "matter_kind" in cond:
        c["matter_kind"] = _text(cond["matter_kind"], 40, "matter_kind").lower()
    if "action_type" in cond:
        t = _text(cond["action_type"], 40, "action_type")
        if t not in _executor_policy():
            raise RuleError(f"action_type must be one of {', '.join(sorted(_executor_policy()))}")
        c["action_type"] = t
    if not c:
        raise RuleError("a rule needs at least one condition")

    bad = set(eff) - {"do", "value"}
    if bad:
        raise RuleError("an engine effect is {'do': ..., 'value': ...}")
    do = eff.get("do")
    if do not in ENGINE_DO:
        raise RuleError(f"effect 'do' must be one of {', '.join(ENGINE_DO)}")
    e: dict = {"do": do}
    v = eff.get("value")
    if do == "ignore":
        if v not in (None, "", True):
            raise RuleError("an ignore rule has no value")
    elif do == "priority":
        if v not in PRIORITIES:
            raise RuleError(f"priority must be one of {', '.join(PRIORITIES)}")
        e["value"] = v
    elif do == "autonomy":
        if v not in AUTONOMY:
            raise RuleError(f"autonomy must be one of {', '.join(AUTONOMY)}")
        t = c.get("action_type")
        if t is None:
            raise RuleError("an autonomy rule names the action_type it is about")
        # Never less careful than the code's policy: a risky type (policy 'ask', e.g. send_reply)
        # stays 'ask'; for the others a rule may ask more, or tell instead of staying silent.
        order = {"silent": 0, "tell": 1, "ask": 2}
        if order[v] < order.get(_executor_policy()[t], 0):
            raise RuleError(f"{t} always needs Owner's OK; a rule cannot make it {v}")
        e["value"] = v
    else:  # calendar, label, note: preferences in plain words
        e["value"] = _text(v, 200 if do == "note" else 60, do)
    return c, e


def _files(cond: dict, eff: dict) -> tuple[dict, dict]:
    bad = set(cond) - set(FILES_COND)
    if bad:
        raise RuleError(f"unknown condition {sorted(bad)[0]!r} (allowed: {', '.join(FILES_COND)})")
    c: dict = {}
    caller = cond.get("caller", FILES_CALLER)
    if not isinstance(caller, str) or not _NAME.match(caller):
        raise RuleError("caller must be a harbor-files caller name")
    c["caller"] = caller
    if cond.get("ext") not in (None, ""):
        x = str(cond["ext"]).lower().lstrip(".")
        if not _EXT.match(x):
            raise RuleError("ext must be a file extension like pdf")
        c["ext"] = x
    if cond.get("name_like") not in (None, ""):
        n = str(cond["name_like"]).lower().strip()
        if not _LIKE.match(n) or not re.search(r"[a-z]", n):
            raise RuleError("name_like is a lowercase name pattern with * for any part, like statement_*")
        n = re.sub(r"\*+", "*", n)
        c["name_like"] = n
    if cond.get("topic_id") not in (None, ""):
        t = str(cond["topic_id"])
        if not (t.isascii() and t.isdigit() and len(t) <= 20):
            raise RuleError("topic_id must be a Telegram topic number")
        c["topic_id"] = t
    if len(c) < 2:
        raise RuleError("a files rule needs ext, name_like or topic_id")

    bad = set(eff) - set(FILES_EFFECT)
    if bad:
        raise RuleError(f"unknown effect {sorted(bad)[0]!r} (allowed: {', '.join(FILES_EFFECT)})")
    cat = eff.get("category")
    if not isinstance(cat, str) or not _SLUG.match(cat) or len(cat) > 40:
        raise RuleError("category must be a category name like finance")
    e: dict = {"category": cat}
    if eff.get("subject") not in (None, ""):
        s = str(eff["subject"])
        if not _SLUG.match(s) or len(s) > 60:
            raise RuleError("subject is lowercase words with hyphens, like chase-bank")
        e["subject"] = s
    tags = eff.get("tags")
    if tags:
        if (
            not isinstance(tags, list)
            or len(tags) > 5
            or not all(isinstance(t, str) and _SLUG.match(t) and len(t) <= 30 for t in tags)
        ):
            raise RuleError("tags are up to 5 lowercase words with hyphens")
        e["tags"] = list(tags)
    return c, e


def validate(domain: str, condition, effect) -> tuple[dict, dict]:
    """(condition, effect) normalized for `domain`, or RuleError. Pure (no database)."""
    if domain not in DOMAINS:
        raise RuleError(f"unknown rule domain {domain!r}")
    if domain not in BUILT:
        raise RuleError("alert rules are designed but not built yet (NIGHT_PLAN Q6)")
    if not isinstance(condition, dict) or not isinstance(effect, dict):
        raise RuleError("condition and effect are objects")
    return _engine(condition, effect) if domain == "engine" else _files(condition, effect)


def describe(domain: str, cond: dict, eff: dict) -> str:
    """A plain line for a rule that came without one."""
    if domain == "files":
        parts = []
        if "topic_id" in cond:
            parts.append(f"files sent in topic {cond['topic_id']}")
        if "name_like" in cond:
            parts.append(f"files named like {cond['name_like']}")
        if "ext" in cond:
            parts.append(f"{cond['ext'].upper()} files" if not parts else f"(.{cond['ext']})")
        dest = eff["category"] + (f"/{eff['subject']}" if eff.get("subject") else "")
        return f"{' '.join(parts) or 'files'} go to {dest}"
    who = []
    if "sender" in cond:
        who.append(f"from {cond['sender']}")
    if "sender_domain" in cond:
        who.append(f"from {cond['sender_domain']}")
    if "subject_has" in cond:
        who.append("with " + " or ".join(repr(w) for w in cond["subject_has"]) + " in the subject")
    if "matter_kind" in cond:
        who.append(f"{cond['matter_kind']} matters")
    if "action_type" in cond:
        who.append(f"for {cond['action_type']}")
    what = {
        "ignore": "ignore",
        "priority": f"priority {eff.get('value')}",
        "autonomy": f"autonomy {eff.get('value')}",
        "calendar": f"calendar {eff.get('value')}",
        "label": f"label {eff.get('value')}",
        "note": str(eff.get("value") or ""),
    }[eff["do"]]
    return f"{what}: {' '.join(who)}"[:PLAIN_MAX]


def deterministic(cond: dict, eff: dict) -> bool:
    """An engine rule the mail probe applies by itself (no model): ignore + sender/domain/subject."""
    return eff.get("do") == "ignore" and bool(cond) and set(cond) <= DETERMINISTIC


def mail_matches(cond: dict, sender: str, subject: str) -> bool:
    """Same test as the probe (engine/probe_mail.filter_reason): every given key must match."""
    addr = (sender or "").strip().lower()
    dom = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    if "sender" in cond and addr != cond["sender"]:
        return False
    if "sender_domain" in cond:
        d = cond["sender_domain"]
        if not (dom == d or dom.endswith("." + d)):
            return False
    if "subject_has" in cond:
        s = (subject or "").lower()
        if not any(w in s for w in cond["subject_has"]):
            return False
    return True


# ---- the store ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Who:
    caller: str = "shelly"
    scope: str = "personal:owner"
    owner: str = "owner"


class RuleStore:
    """Rows of the `rule` table in the coordinator's Database (writes join the caller's tx)."""

    def __init__(self, db):
        self.db = db

    def add(
        self,
        who: Who,
        domain: str,
        condition,
        effect,
        *,
        plain: str = "",
        creator: str,
        origin: str,
        created_from: dict | None = None,
        request_id: str | None = None,
    ) -> tuple[int, bool]:
        """(rule_id, created). Same request id twice = the first rule (created False)."""
        cond, eff = validate(domain, condition, effect)
        plain = " ".join((plain or "").split())[:PLAIN_MAX] or describe(domain, cond, eff)
        now = self.db.now()
        with self.db.tx() as c:
            if request_id:
                prev = c.execute("SELECT rule_id FROM rule WHERE request_id=?", (request_id,)).fetchone()
                if prev is not None:
                    return int(prev[0]), False
            # the same rule again (same domain, condition, effect) is the existing one
            same = c.execute(
                "SELECT rule_id FROM rule WHERE scope=? AND domain=? AND status='active' AND condition=?"
                " AND effect=?",
                (who.scope, domain, _dump(cond), _dump(eff)),
            ).fetchone()
            if same is not None:
                return int(same[0]), False
            cur = c.execute(
                "INSERT INTO rule (caller, scope, owner, domain, condition, effect, plain, creator, origin,"
                " created_from, request_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    who.caller,
                    who.scope,
                    who.owner,
                    domain,
                    _dump(cond),
                    _dump(eff),
                    plain,
                    creator,
                    origin,
                    _dump(created_from or {}),
                    request_id,
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
            self.db.audit(
                creator,
                "rule.add",
                "ok",
                entity=f"rule:{rid}",
                metadata={"domain": domain, "origin": origin, "plain": plain, "request": request_id},
            )
        return rid, True

    def get(self, rule_id: int):
        return self.db.one("SELECT * FROM rule WHERE rule_id=?", (int(rule_id),))

    def set_status(self, rule_id: int, status: str, actor: str) -> str | None:
        """The previous status, or None if there is no such rule."""
        with self.db.tx() as c:
            r = c.execute("SELECT status FROM rule WHERE rule_id=?", (int(rule_id),)).fetchone()
            if r is None:
                return None
            now = self.db.now()
            c.execute(
                "UPDATE rule SET status=?, updated_at=?, removed_at=? WHERE rule_id=?",
                (status, now, now if status == "removed" else None, int(rule_id)),
            )
            self.db.audit(
                actor,
                f"rule.{'remove' if status == 'removed' else 'restore'}",
                "ok",
                entity=f"rule:{rule_id}",
            )
            return r[0]

    def list(self, scope: str, domain: str | None = None, status: str | None = "active", limit: int = 100):
        sql, params = "SELECT * FROM rule WHERE scope=?", [scope]
        if domain:
            sql += " AND domain=?"
            params.append(domain)
        if status:
            sql += " AND status=?"
            params.append(status)
        return self.db.query(sql + " ORDER BY rule_id LIMIT ?", (*params, int(limit)))

    def hit(self, rule_id: int, n: int = 1) -> None:
        with self.db.tx() as c:
            c.execute(
                "UPDATE rule SET hits = hits + ?, last_hit_at=? WHERE rule_id=?",
                (int(n), self.db.now(), int(rule_id)),
            )

    # ---- the mail watcher (engine/email_path.py lease) ------------------------------------------------

    def mail_lease(self, scope: str) -> dict:
        """What a mail watcher's lease carries: `ignore_rules` the probe applies itself and
        `preferences` for the triage prompt. Capped like the lease's own preferences (30)."""
        ignore, prefs = [], []
        for r in self.list(scope, "engine"):
            cond, eff = json.loads(r["condition"]), json.loads(r["effect"])
            if deterministic(cond, eff):
                ignore.append({"id": int(r["rule_id"]), **cond})
            else:
                prefs.append(r["plain"])
        return {"ignore_rules": ignore[:100], "preferences": prefs[:30]}

    def mail_hits(self, scope: str, reason: str) -> None:
        """The probe reported an email filtered by 'rule <id>': count it (active engine rules only)."""
        m = re.fullmatch(r"rule ([0-9]{1,9})", (reason or "").strip())
        if not m:
            return
        r = self.get(int(m.group(1)))
        if r is not None and r["scope"] == scope and r["domain"] == "engine":
            self.hit(int(r["rule_id"]))

    # ---- [Always] requests ------------------------------------------------------------------------------

    def from_request(self, req: dict) -> tuple[int, bool]:
        """A W10 rule request (coordinator/rule_requests.py shape) -> a rule. RuleError if bad."""
        if not isinstance(req, dict) or req.get("v") != 1:
            raise RuleError("not a rule request")
        rid = str(req.get("request_id") or "")
        if not re.fullmatch(r"[0-9TZ]{16}-[0-9a-f]{8}", rid):
            raise RuleError("bad request id")
        by = str(req.get("requested_by") or "")
        if not by.startswith("telegram:"):
            raise RuleError("rule requests come only from Owner's buttons")
        cf = req.get("created_from") if isinstance(req.get("created_from"), dict) else {}
        return self.add(
            Who(),
            str(req.get("domain") or ""),
            req.get("condition"),
            req.get("action"),
            plain=str(req.get("plain") or ""),
            creator="owner",
            origin="button",
            created_from={**cf, "requested_by": by, "requested_at": str(req.get("requested_at") or "")[:30]},
            request_id=rid,
        )

    def drain_spool(self, spool_dir: Path) -> tuple[int, int]:
        """Load `<spool>/*.json` rule requests into rows, then move each to done/ (bad ones to
        bad/). Idempotent by request_id: a crash between the insert and the move loads it again as
        the same rule. Blocking (disk + SQLite): call from a thread. Returns (loaded, bad)."""
        loaded = bad = 0
        if not spool_dir.is_dir():
            return 0, 0
        for p in sorted(spool_dir.glob("*.json")):
            if p.name.startswith("."):
                continue  # a writer's temp file
            try:
                req = json.loads(p.read_text(encoding="utf-8"))
                self.from_request(req)
                dest, loaded = "done", loaded + 1
            except (OSError, ValueError) as e:  # RuleError is a ValueError; so is bad JSON
                log.warning("rule request %s refused: %s", p.name, e)
                dest, bad = "bad", bad + 1
            except sqlite3.Error:
                log.exception("rule request %s: database error, retried next round", p.name)
                continue
            d = spool_dir / dest
            d.mkdir(exist_ok=True, mode=0o700)
            try:
                os.replace(p, d / p.name)
            except OSError:
                log.exception("could not move %s to %s/", p.name, dest)
        return loaded, bad


class DbRuleSink:
    """coordinator.rule_requests sink: the [Always] tap creates the rule at once. If the insert
    fails for a database reason, the request goes to the spool (drained later), so a tap is never
    lost; a request that is not valid raises (the card says so)."""

    def __init__(self, db, spool_dir: Path):
        self.store = RuleStore(db)
        self.spool_dir = spool_dir
        self.last_rule_id: int | None = None

    def record(self, req: dict) -> None:
        try:
            self.last_rule_id, _ = self.store.from_request(req)
        except sqlite3.Error:
            log.exception("rule insert failed; request %s kept in the spool", req.get("request_id"))
            from agent_harbor.coordinator.rule_requests import SpoolRuleSink

            self.last_rule_id = None
            SpoolRuleSink(self.spool_dir).record(req)


def _dump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
