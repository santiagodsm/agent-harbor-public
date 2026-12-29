"""The seam between the pipeline and filing rules (FP section 7 step 1).

Decision Q5 (NIGHT_PLAN section 7, binding): rules do NOT live in files.sqlite. There is one
`rule` table in agent.sqlite with a `domain` column (files, alerts, engine) and one `/rules`,
built by W22. The core only calls `RuleLookup.match("files", facts)` before using a model
verdict. W22's implementation is `AgentDbRules` (below): a read-only read of agent.sqlite; the
coordinator counts hits from the proposal event. `NoRules` stays for tests and for a service
started without agent.sqlite: every file then waits for a lane verdict or a human decision.

Contract for implementations:
- `match` is called from the service's worker thread (never the asyncio loop); it must be quick
  (a local SQLite read) and must not raise for "no rule": return None.
- The returned category / subject / tags are validated by the core exactly like a model
  verdict (category must exist, subject follows FP decision 3); a rule cannot choose a path.
- `domain` is always "files" here; the facts come from the catalog and the caller's hand-off,
  never from model text.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger("agent_harbor.files.rules")

DOMAIN = "files"


@dataclass(frozen=True)
class FileFacts:
    """What a files rule may condition on (FP 8.1 `rule.condition`)."""

    file_id: int
    scope: str
    caller: str
    mime: str | None
    ext: str
    original_name: str
    caption: str | None = None
    chat_id: str | None = None
    topic_id: str | None = None
    sender_id: str | None = None


@dataclass(frozen=True)
class RuleMatch:
    rule_id: int
    category: str
    subject: str | None = None
    tags: tuple[str, ...] = field(default_factory=tuple)


class RuleLookup(Protocol):
    def match(self, domain: str, facts: FileFacts) -> RuleMatch | None: ...


class NoRules:
    """Default until W22: no rules, nothing matches."""

    def match(self, domain: str, facts: FileFacts) -> RuleMatch | None:
        return None


# ---- W22: the agent.sqlite-backed lookup ------------------------------------------------------------


def name_like(original: str) -> str:
    """The name pattern of a file, exactly as the [Always] button builds it
    (coordinator.files_handoff.name_pattern): the stem lowercased, digit runs as '*'
    ('Statement_Oct_2026.pdf' -> 'statement_oct_*'); '' when no letter is left."""
    base = (original or "").rsplit("/", 1)[-1]
    stem, dot, _ext = base.rpartition(".")
    if not dot:
        stem = base
    like = re.sub(r"\d+", "*", stem.lower())
    like = re.sub(r"\*+", "*", like).strip()
    return like[:80] if re.search(r"[a-z]", like) else ""


def like_matches(pattern: str, original: str) -> bool:
    """True when the file name fits `pattern` ('*' = any run of characters, everything else
    literal, case-insensitive). The file's own normalized pattern is tried first, so
    'statement_oct_*' matches every 'Statement_Oct_<year>.pdf'."""
    if not pattern:
        return False
    if name_like(original) == pattern:
        return True
    base = (original or "").rsplit("/", 1)[-1]
    stem = base.rpartition(".")[0] or base
    rx = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(rx, stem.lower()) is not None


def rule_matches(cond: dict, facts: FileFacts) -> bool:
    """Every key in the condition must hold. The caller is required (callers are harbor-files'
    identity boundary: a rule made from the personal bot never applies to another caller)."""
    if not cond.get("caller") or cond["caller"] != facts.caller:
        return False
    if "ext" in cond and (facts.ext or "").lower() != cond["ext"]:
        return False
    if "topic_id" in cond and str(facts.topic_id or "") != str(cond["topic_id"]):
        return False
    if "name_like" in cond and not like_matches(cond["name_like"], facts.original_name):
        return False
    return len(cond) > 1  # caller alone never matches everything


class AgentDbRules:
    """RuleLookup over the `rule` table in agent.sqlite (domain 'files'), for harbor-files.

    harbor-files is its own process. It opens agent.sqlite READ-ONLY for each lookup
    (`mode=ro` URI + `PRAGMA query_only`, 2 s busy timeout), so it can never write the coordinator's
    database, and needs no network endpoint or token. Chosen over a coordinator localhost endpoint
    because: no new listening surface or credential; filing keeps working (without rules) when the
    coordinator is down or restarting; and a WAL reader never blocks the coordinator's writer.
    Any error (no database yet, no `rule` table on an older coordinator, a lock past the timeout)
    = no rule: the file waits for a lane verdict or a human decision, as before W22. Hits are not
    written here: the proposal event carries `by: rule:<id>` and the coordinator counts it.

    Precedence (FP 9 risks): the most specific rule wins (most condition keys), then the newest.
    """

    def __init__(self, db_path: Path, timeout_s: float = 2.0, cache_s: float = 10.0):
        self.db_path = Path(db_path)
        self.timeout_s = timeout_s
        self.cache_s = cache_s
        self._cache: tuple[float, list[tuple[int, dict, dict]]] | None = None
        self._warned = False

    def _rules(self) -> list[tuple[int, dict, dict]]:
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < self.cache_s:
            return self._cache[1]
        rows: list[tuple[int, dict, dict]] = []
        if not self.db_path.is_file():
            raise FileNotFoundError(str(self.db_path))
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=self.timeout_s)
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute(f"PRAGMA busy_timeout={int(self.timeout_s * 1000)}")
            for rid, cond, eff in conn.execute(
                "SELECT rule_id, condition, effect FROM rule WHERE domain=? AND status='active'"
                " ORDER BY rule_id",
                (DOMAIN,),
            ):
                try:
                    c, e = json.loads(cond), json.loads(eff)
                except ValueError:
                    continue
                if isinstance(c, dict) and isinstance(e, dict) and isinstance(e.get("category"), str):
                    rows.append((int(rid), c, e))
        finally:
            conn.close()
        self._cache = (now, rows)
        return rows

    def match(self, domain: str, facts: FileFacts) -> RuleMatch | None:
        if domain != DOMAIN:
            return None
        try:
            rules = self._rules()
        except (OSError, sqlite3.Error) as e:
            if not self._warned:  # once per process: the log must not fill with it
                log.warning("files rules unavailable (%s); filing without rules", e)
                self._warned = True
            return None
        self._warned = False
        best = None
        for rid, cond, eff in rules:
            if rule_matches(cond, facts):
                key = (len(cond), rid)
                if best is None or key > best[0]:
                    best = (key, rid, eff)
        if best is None:
            return None
        _, rid, eff = best
        tags = tuple(t for t in (eff.get("tags") or []) if isinstance(t, str))[:5]
        subject = eff.get("subject") if isinstance(eff.get("subject"), str) else None
        return RuleMatch(rule_id=rid, category=eff["category"], subject=subject, tags=tags)
