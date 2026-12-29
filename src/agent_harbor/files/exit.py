"""Common exit (FP section 7): rules seam -> proposal -> decision -> file with a verified hash.

- Classify: rules first (agent_harbor.files.rules seam, domain 'files'), else a lane's verdict
  (W9). Both are validated the same way: the category must already exist in the catalog (the
  pipeline never creates a top-level category; an unknown one becomes `needs_category_approval`),
  the subject follows FP decision 3, dates are real dates. Nothing from a verdict is a path.
- Propose: v1 asks on every file (FP decision 8): status `awaiting_confirm` + a `proposal` event.
- Decide: accept / change / reject / later, by a caller allowed on the file's scope.
- File: destination built by code (paths.destination); copy inbox -> `<dest>.partial-<id>`, read
  back + compare SHA-256, rename; read the filed copy back once more; write `<stem>.meta.json`
  (a copy of the catalog row, so the catalog can be rebuilt by scanning); ONLY THEN delete the
  inbox copy and mark `filed`, with the catalog and FTS updated in the same transaction.
  The step is idempotent: a `filing` row is resumed by the service after a crash.
W18 (task 0052): files that must be encrypted (sensitive, `identity`, `health`, `finance/taxes`)
are filed as `<dest>.age` through files/secure.py, or HELD in the inbox while the age key is
missing (never filed in clear; status `failed` + hold_reason, never `filing`: see secure.py).
After the FP decision 8 threshold a confident proposal is filed without asking (files/autofile.py)
and reported in the daily digest.
"""

from __future__ import annotations

import json
import logging
from pathlib import PurePosixPath

from agent_harbor.files import autofile, catalog, crypto, secure
from agent_harbor.files.callers import Caller
from agent_harbor.files.homedata import DestinationConflict, DriveUnavailable, HashMismatch
from agent_harbor.files.lanes import policy
from agent_harbor.files.paths import (
    CATEGORY_RE,
    BadPath,
    destination,
    inbox_path,
    slug,
    validate_date,
    validate_subject,
)
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.rules import DOMAIN, FileFacts

log = logging.getLogger("agent_harbor.files.exit")

DECIDABLE = ("landed", "processing", "proposed", "awaiting_confirm")
MAX_FILE_ATTEMPTS = 3
MAX_TAGS = 20


class DecisionError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class NotFound(LookupError):
    """No such file in the caller's scopes (another scope's file looks exactly the same)."""


def category_row(p: Pipeline, path: str):
    return p.db.one("SELECT * FROM category WHERE path = ?", (path,))


def validate_verdict(p: Pipeline, v: dict) -> dict:
    """Normalize a verdict (model, rule or human). Raises DecisionError on malformed input.
    Returns a dict with `category_known` False when the category does not exist yet."""
    if not isinstance(v, dict):
        raise DecisionError("verdict must be an object")
    cat = v.get("category")
    if not isinstance(cat, str) or not CATEGORY_RE.match(cat):
        raise DecisionError("category must be a lowercase word")
    try:
        subject = validate_subject(v.get("subject") or v.get("subfolder"))
        doc_date = validate_date(v.get("doc_date"))
    except BadPath as e:
        raise DecisionError(str(e)) from e
    title = v.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise DecisionError("title must be text up to 200 characters")
    summary = v.get("summary")
    if summary is not None and (not isinstance(summary, str) or len(summary) > 4000):
        raise DecisionError("summary must be text up to 4000 characters")
    tags = v.get("tags") or []
    if not isinstance(tags, list) or len(tags) > MAX_TAGS or not all(isinstance(t, str) for t in tags):
        raise DecisionError(f"tags must be a list of up to {MAX_TAGS} words")
    tags = sorted({slug(t, 40) for t in tags} - {""})
    conf = v.get("confidence")
    if conf is not None and (not isinstance(conf, (int, float)) or not 0 <= conf <= 1):
        raise DecisionError("confidence must be between 0 and 1")
    sensitive = v.get("sensitive")
    if sensitive is not None and not isinstance(sensitive, bool):
        raise DecisionError("sensitive must be true or false")
    row = category_row(p, cat)
    return {
        "category": cat,
        "category_known": row is not None,
        "category_id": row["category_id"] if row else None,
        "default_sensitivity": row["default_sensitivity"] if row else "normal",
        "subject": subject,
        "title": title,
        "summary": summary,
        "doc_date": doc_date,
        "tags": tags,
        "confidence": float(conf) if conf is not None else None,
        "sensitive": sensitive,
    }


def _public(v: dict) -> dict:
    return {
        k: v[k]
        for k in ("category", "subject", "title", "doc_date", "tags", "confidence", "sensitive")
        if k in v
    }


def _sensitivity(v: dict) -> str:
    """Verdict flag, the category default, or an always-encrypted place (W18: finance/taxes)."""
    if v["sensitive"] or v["default_sensitivity"] == "sensitive":
        return "sensitive"
    return "sensitive" if crypto.requires_encryption(None, v["category"], v["subject"]) else "normal"


def _set_tags(c, file_id: int, tags: list[str], source: str) -> None:
    # W21: `matter:<id>` tags are set by code (catalog.link_matter), never by a verdict (verdict
    # tags are slugs, so they cannot contain ':'); a new proposal or a change keeps them.
    c.execute(
        "DELETE FROM file_tag WHERE file_id = ? AND tag_id NOT IN"
        " (SELECT tag_id FROM tag WHERE name LIKE 'matter:%')",
        (file_id,),
    )
    for t in tags:
        c.execute("INSERT INTO tag (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (t,))
        tid = c.execute("SELECT tag_id FROM tag WHERE name = ?", (t,)).fetchone()[0]
        c.execute(
            "INSERT OR IGNORE INTO file_tag (file_id, tag_id, source) VALUES (?, ?, ?)",
            (file_id, tid, source),
        )


def _facts(f, s) -> FileFacts:
    return FileFacts(
        file_id=int(f["file_id"]),
        scope=f["scope"],
        caller=s["caller"],
        mime=f["mime"],
        ext=f["ext"],
        original_name=f["original_name"],
        caption=s["caption"],
        chat_id=s["chat_id"],
        topic_id=s["topic_id"],
        sender_id=s["sender_id"],
    )


def _rule_match(p: Pipeline, f, s):
    try:
        return p.rules.match(DOMAIN, _facts(f, s))
    except Exception:  # noqa: BLE001 - a broken rule store must not stop the pipeline
        log.exception("rule lookup failed for file %s", f["file_id"])
        return None


def _rule_encrypts(p: Pipeline, category: str, subject: str | None) -> bool:
    """The rule's destination is always encrypted (category default or identity/health/taxes)."""
    row = category_row(p, category)
    if row is not None and row["default_sensitivity"] == "sensitive":
        return True
    return crypto.requires_encryption(None, category, subject)


def classify_after_land(p: Pipeline, file_id: int) -> bool:
    """Rules first (the W22 seam). True when a rule produced a proposal.

    Review fix wave B (finding 2): a rule never sees the content, so it cannot tell a passport
    scan from an invoice. For an untrusted source (mail, web, drive, any sender that is not
    The owner on Telegram: lanes/policy.is_trusted) a rule whose destination is NOT encrypted is
    not applied here; the lane runs first and the rule is applied on top of the lane's verdict,
    carrying the lane's sensitivity (see _rule_over_lane). A caption saying "private" makes the
    rule's proposal sensitive (encrypted), as it does for the lane."""
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    srcs = p.db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (file_id,))
    s = srcs[0] if srcs else None
    if f is None or s is None or f["status"] != "landed":
        return False
    if s["intent"] == "instruction":  # W17: a voice note is transcribed first, never auto-filed
        return False
    m = _rule_match(p, f, s)
    if m is None:
        return False
    if not policy.is_trusted(s["channel"], s["sender_id"]) and not _rule_encrypts(p, m.category, m.subject):
        log.info(
            "rule %s not applied to file %s at landing: untrusted source, the lane decides sensitivity first",
            m.rule_id,
            file_id,
        )
        return False
    verdict = {"category": m.category, "subject": m.subject, "tags": list(m.tags), "confidence": 1.0}
    if policy.is_private([x["caption"] for x in srcs]):
        verdict["sensitive"] = True
    try:
        propose(p, file_id, verdict, by=f"rule:{int(m.rule_id)}")
    except DecisionError as e:
        log.warning("rule %s gave an invalid verdict for file %s: %s", m.rule_id, file_id, e)
        return False
    return True


def _rule_over_lane(p: Pipeline, file_id: int, lane_v: dict) -> str | None:
    """A model verdict just came back with an explicit sensitivity: if a files rule matches, its
    category/subject/tags win (the owner's standing choice) and the lane's sensitivity, title,
    summary and date are kept. Returns the new status, or None when no rule applies."""
    if not isinstance(lane_v.get("sensitive"), bool):
        return None
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    s = p.db.one("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id LIMIT 1", (file_id,))
    if f is None or s is None or s["intent"] == "instruction":
        return None
    m = _rule_match(p, f, s)
    if m is None:
        return None
    rv = {
        "category": m.category,
        "subject": m.subject,
        "tags": list(m.tags),
        "confidence": 1.0,
        "sensitive": lane_v["sensitive"],
        "title": lane_v.get("title"),
        "summary": lane_v.get("summary"),
        "doc_date": lane_v.get("doc_date"),
    }
    try:
        return _propose(p, file_id, rv, by=f"rule:{int(m.rule_id)}")
    except DecisionError as e:
        log.warning("rule %s over the lane verdict of file %s refused: %s", m.rule_id, file_id, e)
        return None


def propose(p: Pipeline, file_id: int, verdict: dict, by: str) -> str:
    """Record a proposal (from a rule or a lane) and ask the caller. Returns the new status."""
    with p.work_lock:
        return _propose(p, file_id, verdict, by)


def _propose(p: Pipeline, file_id: int, verdict: dict, by: str) -> str:
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None:
        raise NotFound(file_id)
    if f["status"] not in DECIDABLE:
        raise DecisionError(f"file is {f['status']}", 409)
    v = validate_verdict(p, verdict)
    now = p.db.now()
    source = "rule" if by.startswith("rule:") else "model"
    with p.db.tx() as c:
        c.execute(
            "INSERT INTO decision (file_id, proposed, action, decided_by, decided_at) VALUES (?, ?,"
            " 'propose', ?, ?)",
            (file_id, json.dumps(_public(v)), by, now),
        )
        sens = _sensitivity(v)
        if by.startswith("rule:") and f["sensitivity"] == "sensitive":
            sens = "sensitive"  # a rule (blind to content) never downgrades a file found sensitive
        c.execute(
            "UPDATE file SET status = 'awaiting_confirm', category_id = ?, subfolder = ?, title ="
            " COALESCE(?, title),"
            " summary = COALESCE(?, summary), doc_date = COALESCE(?, doc_date), confidence = ?,"
            " classified_by = ?,"
            " sensitivity = ?, updated_at = ? WHERE file_id = ?",
            (
                v["category_id"],
                v["subject"],
                v["title"],
                v["summary"],
                v["doc_date"],
                v["confidence"],
                by,
                sens,
                now,
                file_id,
            ),
        )
        _set_tags(c, file_id, v["tags"], source)
    # review fix wave B (2): a rule deferred at landing (untrusted source) applies now, on top of
    # the lane's sensitivity verdict
    if by.startswith("model:"):
        st = _rule_over_lane(p, file_id, v)
        if st is not None:
            return st
    # W22: `by` ('rule:<id>' or the lane) lets the caller count a rule's hit and say so on the card
    if not v["category_known"]:
        p.emit("needs_category_approval", file_id, {"proposed": _public(v), "by": by})
        return "awaiting_confirm"
    # W18, FP decision 8: past the threshold, a confident, non-sensitive proposal into a known
    # subfolder is filed without asking (decision `auto`); it is listed in the daily digest
    if autofile.eligible(p, file_id, v, by):
        return _file_automatically(p, file_id, _public(v))
    p.emit(
        "proposal",
        file_id,
        {"proposed": _public(v), "scope": f["scope"], "name": f["original_name"], "by": by},
    )
    return "awaiting_confirm"


def _file_automatically(p: Pipeline, file_id: int, final: dict) -> str:
    """FP decision 8: record an `auto` accept (never counted as feedback) and file now. The caller
    gets the `filed` event (with auto = true) instead of a proposal."""
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "INSERT INTO decision (file_id, proposed, final, action, decided_by, decided_at) VALUES (?,"
            " ?, ?, 'accept', 'auto', ?)",
            (file_id, json.dumps(final), json.dumps(final), now),
        )
        c.execute(
            "UPDATE file SET status = 'filing', attempts = 0, updated_at = ? WHERE file_id = ?",
            (now, file_id),
        )
        c.execute(
            "INSERT INTO job (file_id, stage, status, attempts, started_at) VALUES (?, 'file',"
            " 'running', 0, ?)"
            " ON CONFLICT(file_id, stage) DO UPDATE SET status = 'running', error = NULL",
            (file_id, now),
        )
    log.info("file %s filed automatically (FP decision 8)", file_id)
    return _file_now(p, file_id)


def _caller_file(p: Pipeline, caller: Caller, file_id: int):
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None or not caller.allows(f["scope"]):
        raise NotFound(file_id)
    return f


def decide(p: Pipeline, caller: Caller, file_id: int, action: str, fields: dict | None = None) -> dict:
    """A human decision relayed by `caller`. Scope-checked; returns {'status': ...}."""
    with p.work_lock:
        return _decide(p, caller, file_id, action, fields)


def _decide(p: Pipeline, caller: Caller, file_id: int, action: str, fields: dict | None) -> dict:
    fields = fields or {}
    f = _caller_file(p, caller, file_id)
    if action not in ("accept", "change", "reject", "later"):
        raise DecisionError("action must be accept, change, reject or later")
    if f["status"] not in DECIDABLE:
        raise DecisionError(f"file is {f['status']}", 409)
    now = p.db.now()
    last = p.db.one(
        "SELECT proposed FROM decision WHERE file_id = ? AND action = 'propose' ORDER BY decision_id"
        " DESC LIMIT 1",
        (file_id,),
    )
    proposed = last["proposed"] if last else None
    who = f"human:{caller.name}"

    if action == "later":
        with p.db.tx() as c:
            c.execute(
                "INSERT INTO decision (file_id, proposed, action, decided_by, decided_at) VALUES (?, ?,"
                " 'later', ?, ?)",
                (file_id, proposed, who, now),
            )
        return {"status": f["status"]}

    if action == "reject":
        # FP decision 11: rejected files kept 30 days in inbox/_trash (pruning: W18/later)
        if f["inbox_path"]:
            trash = inbox_path(f["scope"], f["received_at"][:10], file_id, f["safe_name"], trash=True)
            try:
                p.homedata.move(PurePosixPath(f["inbox_path"]), trash)
            except DriveUnavailable as e:
                raise DecisionError(str(e), 503) from e
        with p.db.tx() as c:
            c.execute(
                "INSERT INTO decision (file_id, proposed, action, decided_by, decided_at) VALUES (?, ?,"
                " 'reject', ?, ?)",
                (file_id, proposed, who, now),
            )
            c.execute(
                "UPDATE file SET status = 'rejected', inbox_path = NULL, updated_at = ? WHERE file_id = ?",
                (now, file_id),
            )
        p.emit("rejected", file_id, {})
        return {"status": "rejected"}

    if action == "accept":
        if f["category_id"] is None or proposed is None:
            raise DecisionError("nothing proposed yet; use change with a category", 409)
        final = json.loads(proposed)
        cat_ok = category_row(p, final.get("category", ""))
        if cat_ok is None:
            raise DecisionError("the proposed category does not exist yet", 409)
        updates = {"classified_by": f["classified_by"]}
    else:  # change
        merged = dict(json.loads(proposed)) if proposed else {}
        merged.update(
            {k: v for k, v in fields.items() if k in ("category", "subject", "title", "doc_date", "tags")}
        )
        v = validate_verdict(p, merged)
        if not v["category_known"]:
            raise DecisionError("unknown category; a new top-level category needs approval first")
        final = _public(v)
        updates = {"classified_by": "human"}
        with p.db.tx() as c:
            sens = _sensitivity(v)
            c.execute(
                "UPDATE file SET category_id = ?, subfolder = ?, title = COALESCE(?, title), doc_date ="
                " COALESCE(?, doc_date),"
                " sensitivity = ?, updated_at = ? WHERE file_id = ?",
                (v["category_id"], v["subject"], v["title"], v["doc_date"], sens, now, file_id),
            )
            _set_tags(c, file_id, v["tags"], "human")
    with p.db.tx() as c:
        c.execute(
            "INSERT INTO decision (file_id, proposed, final, action, decided_by, decided_at) VALUES (?,"
            " ?, ?, ?, ?, ?)",
            (file_id, proposed, json.dumps(final), action, who, now),
        )
        c.execute(
            "UPDATE file SET status = 'filing', classified_by = ?, attempts = 0, updated_at = ? WHERE"
            " file_id = ?",
            (updates["classified_by"], now, file_id),
        )
        c.execute(
            "INSERT INTO job (file_id, stage, status, attempts, started_at) VALUES (?, 'file',"
            " 'running', 0, ?)"
            " ON CONFLICT(file_id, stage) DO UPDATE SET status = 'running', error = NULL",
            (file_id, now),
        )
    status = file_now(p, file_id)
    return {"status": status}


def _meta(p: Pipeline, file_id: int, final_rel: str) -> bytes:
    f = dict(p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,)))
    for k in ("staging_path", "inbox_path", "last_error", "attempts", "hold_reason", "held_at"):
        f.pop(k, None)
    f["final_path"] = final_rel
    f["encrypted"] = int(final_rel.endswith(secure.AGE_SUFFIX))  # W18: true for the copy it describes
    cat = p.db.one("SELECT path FROM category WHERE category_id = ?", (f["category_id"],))
    f["category"] = cat["path"] if cat else None
    f["tags"] = [
        r["name"]
        for r in p.db.query(
            "SELECT t.name FROM file_tag ft JOIN tag t ON t.tag_id = ft.tag_id WHERE ft.file_id = ?"
            " ORDER BY t.name",
            (file_id,),
        )
    ]
    f["sources"] = [
        {k: r[k] for k in r.keys() if k not in ("file_id", "source_id")}
        for r in p.db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (file_id,))
    ]
    return json.dumps({"v": 1, "file": f}, ensure_ascii=False, indent=2, sort_keys=True).encode()


def _record_failure(p: Pipeline, file_id: int, why: str, final: bool) -> None:
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET last_error = ?, attempts = attempts + 1, updated_at = ?"
            + (", status = 'failed'" if final else "")
            + " WHERE file_id = ?",
            (why[:500], now, file_id),
        )
        c.execute(
            "UPDATE job SET status = ?, attempts = attempts + 1, error = ? WHERE file_id = ? AND stage ="
            " 'file'",
            ("failed" if final else "waiting", why[:500], file_id),
        )
    if final:
        p.emit("failed", file_id, {"error": why})


def file_now(p: Pipeline, file_id: int) -> str:
    """Run (or resume) the filing step. Returns the file's status afterwards."""
    with p.work_lock:
        return _file_now(p, file_id)


def _file_now(p: Pipeline, file_id: int) -> str:
    f = p.db.one(
        "SELECT f.*, c.path AS category FROM file f LEFT JOIN category c ON c.category_id = f.category_id"
        " WHERE f.file_id = ?",
        (file_id,),
    )
    if f is None:
        raise NotFound(file_id)
    if f["status"] != "filing":
        return f["status"]
    if not f["category"]:
        _record_failure(p, file_id, "no category", final=True)
        return "failed"
    # W18: must this file be encrypted? Then never in clear: hold it while the key is missing
    enc = secure.needs_encryption(f)
    if enc:
        why = p.age.status()
        if why is not None:
            secure.hold(p, file_id, why)  # leaves `filing` (review fix wave B, finding 1)
            return "held"
    # 1. destination, built by code once and kept stable across resumes
    if f["final_path"]:
        final = PurePosixPath(f["final_path"])
    else:
        when = f["doc_date"] or f["received_at"][:10]
        title = f["title"] or PurePosixPath(f["safe_name"]).stem
        final = destination(f["scope"], f["category"], f["subfolder"], when, title, f["sha256"], f["ext"])
    if enc:
        final = secure.encrypted_name(final)  # FP 7 step 2: `.age` appended
    if str(final) != f["final_path"]:
        with p.db.tx() as c:
            c.execute("UPDATE file SET final_path = ? WHERE file_id = ?", (str(final), file_id))
    inbox = PurePosixPath(f["inbox_path"]) if f["inbox_path"] else None
    try:
        # 2. copy inbox -> library (partial + read-back hash + rename), or accept a finished copy
        if inbox is not None and p.homedata.exists(inbox):
            if enc:
                if not secure.stored_matches(p, f, final):
                    try:
                        secure.copy_encrypted(p, f, inbox, final)
                    except DestinationConflict:
                        final = _renamed(p, file_id, final)
                        secure.copy_encrypted(p, f, inbox, final)
            else:
                try:
                    p.homedata.copy_within(inbox, final, f["sha256"], f["size"], tag=str(file_id))
                except DestinationConflict:
                    # same name, different bytes (sha8 collision or a hand-placed file): never overwrite
                    final = _renamed(p, file_id, final)
                    p.homedata.copy_within(inbox, final, f["sha256"], f["size"], tag=str(file_id))
        # 3. independent read-back of the filed copy: the inbox copy goes only if this matches
        if enc:
            secure.verify_stored(p, file_id, final)  # the ciphertext hash recorded before the copy
        else:
            got = p.homedata.sha256(final, f["size"])
            if got != f["sha256"]:
                raise HashMismatch(f"filed copy hash {str(got)[:12]} != {f['sha256'][:12]}")
        # 4. sidecar with the catalog row (rebuild-by-scan source of truth); encrypted for .age files
        secure.write_meta(p, final, _meta(p, file_id, str(final)), enc)
        # 5. only now remove the inbox copy
        if inbox is not None:
            p.homedata.unlink(inbox)
    except DriveUnavailable as e:
        _record_failure(p, file_id, str(e), final=False)
        return "filing"
    except crypto.CryptoUnavailable as e:  # the key went away in the middle: hold, never clear
        secure.hold(p, file_id, str(e))
        return "held"
    except (HashMismatch, OSError, crypto.CryptoError) as e:
        attempts = int(f["attempts"]) + 1
        _record_failure(
            p, file_id, f"filing failed: {e}", final=attempts >= MAX_FILE_ATTEMPTS or inbox is None
        )
        return "failed" if attempts >= MAX_FILE_ATTEMPTS or inbox is None else "filing"
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET status = 'filed', filed_at = ?, final_path = ?, inbox_path = NULL,"
            " last_error = NULL, encrypted = ?, hold_reason = NULL, held_at = NULL,"
            " sensitivity = CASE WHEN ? THEN 'sensitive' ELSE sensitivity END,"
            " updated_at = ? WHERE file_id = ?",
            (now, str(final), int(enc), int(enc), now, file_id),
        )
        c.execute(
            "UPDATE job SET status = 'done', attempts = attempts + 1, error = NULL, finished_at = ?"
            " WHERE file_id = ? AND stage = 'file'",
            (now, file_id),
        )
        catalog.reindex(c, file_id)
    p.mark_dirty(f["scope"])
    p.emit(
        "filed",
        file_id,
        {
            "path": str(final),
            "category": f["category"],
            "subject": f["subfolder"],
            "title": f["title"],
            "scope": f["scope"],
            "encrypted": bool(enc),
            "auto": _last_decided_by(p, file_id) == "auto",
        },
    )
    return "filed"


def _renamed(p: Pipeline, file_id: int, final: PurePosixPath) -> PurePosixPath:
    """`x_sha8.pdf` -> `x_sha8-<id>.pdf`; `x_sha8.pdf.age` -> `x_sha8-<id>.pdf.age`."""
    enc = final.name.endswith(secure.AGE_SUFFIX)
    base = final.with_name(final.name[: -len(secure.AGE_SUFFIX)]) if enc else final
    new = base.with_name(f"{base.stem}-{file_id}{base.suffix}")
    if enc:
        new = secure.encrypted_name(new)
    with p.db.tx() as c:
        c.execute("UPDATE file SET final_path = ? WHERE file_id = ?", (str(new), file_id))
    return new


def _last_decided_by(p: Pipeline, file_id: int) -> str | None:
    r = p.db.one(
        "SELECT decided_by FROM decision WHERE file_id = ? AND action IN ('accept', 'change')"
        " ORDER BY decision_id DESC LIMIT 1",
        (file_id,),
    )
    return r["decided_by"] if r else None
