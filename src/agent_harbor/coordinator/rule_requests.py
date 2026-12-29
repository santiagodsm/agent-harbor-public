"""Rule requests: the [Always] button's interface (W10), wired to the `rule` table by W22.

W22 (task 0056) status: `RuleRequests.for_home` now uses `engine.rules.DbRuleSink`: a tap
inserts the rule at once (idempotent by `request_id`); only a database error falls back to the
spool below, and `RuleStore.drain_spool` (coordinator start + every minute, gateway/rules_command)
loads spool files into rows and moves them to `done/` (bad ones to `bad/`). The text below is
W10's original contract, kept because older requests in the spool use it.

Q5 (NIGHT_PLAN section 7, binding): there is ONE `rule` table in agent.sqlite with a `domain`
column (`files`, `alerts`, `engine`) and one `/rules`. W22 creates it (agent.sqlite migration
0021, a later wave). Until then an [Always] tap is recorded here, nothing applies it:

- one JSON file per request in `<home>/spool/rules-pending/<domain>-<id>.json` (tmp + fsync +
  rename), with the domain, the condition, the action, where it came from and who asked;
- one `audit_event` row (`rule.request`, result `pending`) in agent.sqlite, so it is visible in the
  normal audit trail even if the spool is lost.

What W22 must wire (also in the design notes, W10 section):
1. On start (and on each tick), drain `spool/rules-pending/*.json` into `rule` rows (same domain,
   condition, action, created_from), then move each file to `done/`; idempotent by `request_id`.
2. Replace `SpoolRuleSink` in `RuleRequests` with a sink that inserts into `rule` directly (the
   `record` signature stays), so new [Always] taps create the rule at once.
3. Provide the files `RuleLookup` (agent_harbor.files.rules) over those rows for harbor-files.

Condition / action shapes for domain `files` (the keys of files.rules.FileFacts / RuleMatch):
  condition: {"caller", "ext", "name_like" (lowercase, digit runs as '*'), "topic_id"?}
  action:    {"category", "subject"?, "tags"?}
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Protocol

DOMAINS = ("files", "alerts", "engine")


def spool_dir(home: Path) -> Path:
    return home / "spool" / "rules-pending"


class RuleSink(Protocol):
    def record(self, req: dict) -> None: ...


class SpoolRuleSink:
    """Writes each request as one JSON file; never overwrites (fresh random id per request)."""

    def __init__(self, spool_dir: Path):
        self.dir = spool_dir

    def record(self, req: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.dir / f"{req['domain']}-{req['request_id']}.json"
        tmp = self.dir / f".tmp-{path.name}-{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, json.dumps(req, ensure_ascii=False, sort_keys=True).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)


class RuleRequests:
    def __init__(self, db, sink: RuleSink):
        self.db = db
        self.sink = sink

    @classmethod
    def for_home(cls, db, home: Path) -> RuleRequests:
        # W22: direct insert into `rule`; the spool is only the fallback on a database error
        from agent_harbor.engine.rules import DbRuleSink

        return cls(db, DbRuleSink(db, spool_dir(home)))

    def record(
        self, domain: str, condition: dict, action: dict, created_from: dict, actor: str, plain: str
    ) -> str:
        """Record one [Always] request. Returns its id. Blocking (disk + SQLite): call it from a
        worker thread when on the event loop."""
        if domain not in DOMAINS:
            raise ValueError(f"unknown rule domain {domain!r}")
        rid = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)
        req = {
            "v": 1,
            "request_id": rid,
            "domain": domain,
            "condition": condition,
            "action": action,
            "created_from": created_from,
            "requested_by": actor,
            "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "plain": plain[:300],
            "status": "pending",  # the sink turns it into a `rule` row (W22)
        }
        self.sink.record(req)
        self.db.audit(
            actor,
            "rule.request",
            "pending",
            entity=f"{domain}:{rid}",
            metadata={"condition": condition, "action": action, "plain": plain[:300]},
        )
        return rid
