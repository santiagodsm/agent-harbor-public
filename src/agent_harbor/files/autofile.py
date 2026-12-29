"""Auto-file threshold and the filing digest (W18, task 0052; FP decision 8).

FP decision 8: "v1 asks you on every file. After 50 confirmed files with 90% or more accepted
unchanged, auto-file when confidence is 0.85 or higher, except sensitive files and new
subfolders, with one daily digest message. Low confidence always asks."

How it is measured (code only, from the `decision` audit trail):
- A *confirmed* file is a human `accept` or `change` of a proposal made by a model or a rule
  (`model:*` / `rule:*`). Catalog-only proposals (`lane:local`, confidence 0) are not counted:
  nobody predicted anything there.
- The accept rate is taken over the most recent `WINDOW` (50) confirmed decisions, so the switch
  turns itself off again if proposals get worse. Auto decisions never count (no feedback in them).
- Global across scopes and callers (one owner today; FAMILY_PHASE may split it per caller).

A proposal is filed without asking only when ALL hold: the switch is on (`HARBOR_FILES_AUTO_FILE`),
the threshold is met, the proposal comes from a model or a rule with confidence >= 0.85, the
category exists, the file is not sensitive and does not need encryption, its subfolder (if any)
already has filed files in that scope and category, the real type matches the extension, and the
file arrived as an archive (not as an instruction). Everything else is asked as before.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from agent_harbor.db.repository import iso, parse_iso
from agent_harbor.files import crypto, secure
from agent_harbor.files.paths import scope_matches
from agent_harbor.files.pipeline import Pipeline

AUTO_MIN_CONFIRMED = 50
AUTO_MIN_ACCEPT_RATE = 0.90
AUTO_MIN_CONFIDENCE = 0.85
WINDOW = 50
PENDING_REMIND_DAYS = 3  # FP decision 11: pending files are never deleted; a reminder after 3 days
DIGEST_MAX_ITEMS = 30


def _confirmed(p: Pipeline, limit: int | None = None) -> list[str]:
    """Actions ('accept' / 'change') of human decisions on model or rule proposals, newest first."""
    sql = (
        "SELECT d.action, (SELECT q.decided_by FROM decision q WHERE q.file_id = d.file_id AND"
        " q.action = 'propose' AND q.decision_id < d.decision_id ORDER BY q.decision_id DESC LIMIT 1)"
        " AS proposer FROM decision d WHERE d.decided_by LIKE 'human:%' AND d.action IN ('accept',"
        " 'change') ORDER BY d.decision_id DESC"
    )
    out = []
    for r in p.db.query(sql):
        who = r["proposer"] or ""
        if who.startswith("model:") or who.startswith("rule:"):
            out.append(r["action"])
            if limit is not None and len(out) >= limit:
                break
    return out


def stats(p: Pipeline) -> dict:
    """{'confirmed', 'window', 'accepted', 'rate', 'active', 'enabled'} for health and /files."""
    all_actions = _confirmed(p)
    recent = all_actions[:WINDOW]
    accepted = sum(1 for a in recent if a == "accept")
    rate = accepted / len(recent) if recent else 0.0
    active = len(all_actions) >= AUTO_MIN_CONFIRMED and rate >= AUTO_MIN_ACCEPT_RATE
    return {
        "enabled": bool(p.cfg.auto_file),
        "confirmed": len(all_actions),
        "window": len(recent),
        "accepted": accepted,
        "rate": round(rate, 3),
        "active": bool(p.cfg.auto_file and active),
        "needs": {
            "confirmed": AUTO_MIN_CONFIRMED,
            "rate": AUTO_MIN_ACCEPT_RATE,
            "confidence": AUTO_MIN_CONFIDENCE,
        },
    }


def _known_subfolder(p: Pipeline, scope: str, category_id: int, subject: str | None) -> bool:
    if not subject:
        return True  # filing straight under the category (by year) is not a new subfolder
    r = p.db.one(
        "SELECT 1 FROM file WHERE scope = ? AND category_id = ? AND subfolder = ? AND status = 'filed'"
        " LIMIT 1",
        (scope, category_id, subject),
    )
    return r is not None


def lane_cleared(p: Pipeline, file_id: int) -> bool:
    """The latest model verdict for this file exists and says `sensitive: false` (not missing)."""
    r = p.db.one(
        "SELECT proposed FROM decision WHERE file_id = ? AND action = 'propose' AND decided_by LIKE"
        " 'model:%' ORDER BY decision_id DESC LIMIT 1",
        (file_id,),
    )
    if r is None or not r["proposed"]:
        return False
    try:
        return json.loads(r["proposed"]).get("sensitive") is False
    except (ValueError, AttributeError):
        return False


def eligible(p: Pipeline, file_id: int, v: dict, by: str) -> bool:
    """`v` is exit.validate_verdict's result for the proposal just recorded by `by`."""
    if not p.cfg.auto_file:
        return False
    if not (by.startswith("model:") or by.startswith("rule:")):
        return False
    # review fix wave B (2): a rule never reads the file, so a rule proposal is auto-filed only when
    # the lane also ran on this file and said, explicitly, that it is not sensitive
    if by.startswith("rule:") and not lane_cleared(p, file_id):
        return False
    conf = v.get("confidence")
    if not v.get("category_known") or conf is None or conf < AUTO_MIN_CONFIDENCE:
        return False
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None or f["status"] != "awaiting_confirm" or f["type_mismatch"]:
        return False
    if f["sensitivity"] != "normal" or crypto.requires_encryption(
        f["sensitivity"], v["category"], v["subject"]
    ):
        return False
    first = p.db.one(
        "SELECT intent FROM file_source WHERE file_id = ? ORDER BY source_id LIMIT 1", (file_id,)
    )
    if first is None or first["intent"] != "archive":
        return False
    if not _known_subfolder(p, f["scope"], v["category_id"], v["subject"]):
        return False
    # last, the (slightly more expensive) threshold over the decision history
    return stats(p)["active"]


STALE_MIN_CONFIDENCE = 0.75  # task 0141: a proposal nobody answered for 3 days


def file_stale(p: Pipeline, limit: int = 5) -> list[int]:
    """Task 0141 (the owner 2026-11-16: the agents do the chores): a file that has waited for his
    answer longer than PENDING_REMIND_DAYS is filed where it was proposed, without the 50-decision
    threshold, when every other auto-file rule holds: a model (or lane-cleared rule) proposal with
    confidence >= STALE_MIN_CONFIDENCE, a known category, a subfolder that already holds filed files,
    not sensitive, no encryption needed, the type matches, it arrived as an archive. Recorded as an
    `auto` accept (listed in the daily digest as filed automatically). Everything else keeps
    waiting. Returns the file ids filed."""
    if not p.cfg.auto_file:
        return []
    from agent_harbor.files import exit as X

    old = iso(p.db.clock() - timedelta(days=PENDING_REMIND_DAYS))
    done: list[int] = []
    for f in p.db.query(
        "SELECT * FROM file WHERE status = 'awaiting_confirm' AND received_at < ? AND type_mismatch = 0"
        " AND sensitivity = 'normal' ORDER BY received_at LIMIT ?",
        (old, limit),
    ):
        fid = int(f["file_id"])
        last = p.db.one(
            "SELECT proposed, decided_by FROM decision WHERE file_id = ? AND action = 'propose'"
            " ORDER BY decision_id DESC LIMIT 1",
            (fid,),
        )
        if last is None or not last["proposed"]:
            continue
        by = str(last["decided_by"] or "")
        if not (by.startswith("model:") or (by.startswith("rule:") and lane_cleared(p, fid))):
            continue
        try:
            v = X.validate_verdict(p, json.loads(last["proposed"]))
        except (ValueError, TypeError, AttributeError):
            continue
        conf = v.get("confidence")
        if not v.get("category_known") or conf is None or conf < STALE_MIN_CONFIDENCE:
            continue
        if crypto.requires_encryption(f["sensitivity"], v["category"], v["subject"]):
            continue
        first = p.db.one(
            "SELECT intent FROM file_source WHERE file_id = ? ORDER BY source_id LIMIT 1", (fid,)
        )
        if first is None or first["intent"] != "archive":
            continue
        if not v.get("subject") or not _known_subfolder(p, f["scope"], v["category_id"], v["subject"]):
            continue
        X._file_automatically(p, fid, X._public(v))
        done.append(fid)
    return done


def digest(p: Pipeline, patterns: tuple[str, ...] | list[str], since: str | None) -> dict:
    """The filing part of the daily digest (folded into the engine digest by the personal bot).
    Built by code: files filed automatically since `since`, files held for the encryption key,
    files waiting for a decision longer than 3 days. Scope-filtered twice (SQL and Python)."""
    now = p.db.clock()
    if since:
        try:
            since_dt = parse_iso(since)
        except ValueError:
            try:
                since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
                if since_dt.tzinfo is None:
                    since_dt = since_dt.replace(tzinfo=UTC)
            except ValueError:
                since_dt = now - timedelta(days=1)
    else:
        since_dt = now - timedelta(days=1)
    since_dt = max(since_dt, now - timedelta(days=7))  # a long outage never dumps weeks of files

    def allowed(scope: str) -> bool:
        return any(scope_matches(scope, pat) for pat in patterns)

    auto = [
        r
        for r in p.db.query(
            "SELECT f.file_id, f.scope, f.title, f.original_name, f.subfolder, f.final_path, f.filed_at,"
            " c.path AS category, d.decided_at FROM decision d JOIN file f ON f.file_id = d.file_id"
            " LEFT JOIN category c ON c.category_id = f.category_id WHERE d.decided_by = 'auto' AND"
            " d.action = 'accept' AND d.decided_at > ? AND f.status = 'filed' ORDER BY d.decision_id",
            (iso(since_dt),),
        )
        if allowed(r["scope"])
    ]
    held = [
        r
        for r in p.db.query(
            "SELECT file_id, scope, original_name, held_at FROM file WHERE " + secure.HELD_SQL
            + " ORDER BY file_id"
        )
        if allowed(r["scope"])
    ]
    old = iso(now - timedelta(days=PENDING_REMIND_DAYS))
    stale = [
        r
        for r in p.db.query(
            "SELECT file_id, scope, original_name, received_at FROM file WHERE status IN ('landed',"
            " 'processing', 'proposed', 'awaiting_confirm') AND received_at < ? ORDER BY received_at",
            (old,),
        )
        if allowed(r["scope"])
    ]

    def where(r) -> str:
        parts = [r["category"] or "?"]
        if r["subfolder"]:
            parts.append(r["subfolder"])
        return "/".join(parts)

    return {
        "since": iso(since_dt),
        "auto_filed": [
            {
                "file_id": int(r["file_id"]),
                "title": r["title"] or r["original_name"],
                "where": where(r),
                "filed_at": r["filed_at"],
            }
            for r in auto[:DIGEST_MAX_ITEMS]
        ],
        "auto_filed_total": len(auto),
        "held": len(held),
        "held_reason": crypto.HOLD_REASON if held else None,
        "pending_over_3_days": len(stale),
    }


# The pure formatter lives on the coordinator side (gateway/files_digest.py) so the coordinator
# never imports harbor-files internals (Rule 1 walk: autofile reaches crypto/resources, which start
# processes). Re-exported here for harbor-files' own callers and tests. Integration (wave B).
from agent_harbor.gateway.files_digest import digest_lines  # noqa: E402,F401
