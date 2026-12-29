"""Catalog reads and full-text search (FP section 8.2). Always filtered by the caller's scopes.

`file_fts` (FTS5, `unicode61 remove_diacritics 2`) holds one row per filed file, rowid = file_id:
title, summary, body (file_text, never for sensitive files), tags (with Spanish aliases and the
category labels), people (person/org entities), original name. Sensitive files are found by
title, tags, dates and summary only.

User queries never reach FTS syntax: words are extracted and each becomes a quoted term (prefix
match from 3 characters), all required.
"""

from __future__ import annotations

import re
import sqlite3

from agent_harbor.files.paths import scope_matches
from agent_harbor.files.store import FilesDB

SEARCHABLE = ("filed",)
_WORD = re.compile(r"\w+", re.UNICODE)


def reindex(c: sqlite3.Connection, file_id: int) -> None:
    """Rebuild the FTS row of one file (inside the caller's transaction)."""
    f = c.execute(
        "SELECT f.*, cat.label_en, cat.label_es, cat.path AS category FROM file f"
        " LEFT JOIN category cat ON cat.category_id = f.category_id WHERE f.file_id = ?",
        (file_id,),
    ).fetchone()
    c.execute("DELETE FROM file_fts WHERE rowid = ?", (file_id,))
    if f is None or f["status"] not in SEARCHABLE:
        return
    body = ""
    if f["sensitivity"] != "sensitive":
        body = "\n".join(
            r[0] for r in c.execute("SELECT content FROM file_text WHERE file_id = ?", (file_id,))
        )
    tags = [
        f"{r['name']} {r['alias_es'] or ''}".strip()
        for r in c.execute(
            "SELECT t.name, t.alias_es FROM file_tag ft JOIN tag t ON t.tag_id = ft.tag_id WHERE"
            " ft.file_id = ?",
            (file_id,),
        )
    ]
    tags += [x for x in (f["category"], f["label_en"], f["label_es"], f["subfolder"]) if x]
    people = [
        r[0]
        for r in c.execute(
            "SELECT value FROM entity WHERE file_id = ? AND kind IN ('person', 'org')", (file_id,)
        )
    ]
    title = f["title"] or ""
    if f["doc_date"]:
        title = f"{title} {f['doc_date']}".strip()
    c.execute(
        "INSERT INTO file_fts (rowid, title, summary, body, tags, people, original_name) VALUES (?, ?,"
        " ?, ?, ?, ?, ?)",
        (file_id, title, f["summary"] or "", body, " ".join(tags), " ".join(people), f["original_name"]),
    )


def build_match(q: str) -> str | None:
    words = [w for w in _WORD.findall(q or "")][:12]
    if not words:
        return None
    # each word quoted (no FTS operators can be injected); prefix match for words of 3+ chars
    return " ".join(f'"{w}"*' if len(w) >= 3 else f'"{w}"' for w in words)


def _scope_sql(patterns: tuple[str, ...] | list[str]) -> tuple[str, list]:
    """SQL condition on f.scope for the caller's patterns (exact, or prefix for `x*`)."""
    parts, args = [], []
    for p in patterns:
        if p.endswith("*"):
            parts.append("substr(f.scope, 1, ?) = ?")
            args += [len(p) - 1, p[:-1]]
        else:
            parts.append("f.scope = ?")
            args.append(p)
    return "(" + " OR ".join(parts or ["0"]) + ")", args


def find(
    db: FilesDB,
    q: str,
    patterns: tuple[str, ...] | list[str],
    scope: str | None = None,
    limit: int = 10,
    category: str | None = None,
    kind: str | None = None,
    year: str | None = None,
) -> list[dict]:
    """Full-text search over filed files in the caller's scopes. W10 filters (`/find in:finance
    type:pdf 2025`): `category` = top-level category path, `kind` = extension or coarse type
    (pdf, image, audio...), `year` = YYYY of the document date (else the received date). A query
    with filters and no words lists the newest matching files."""
    match = build_match(q)
    filters = {k: v for k, v in (("category", category), ("kind", kind), ("year", year)) if v}
    if match is None and not filters:
        return []
    cond, args = _scope_sql(patterns)
    if match is not None:
        sql = (
            "SELECT f.*, cat.path AS category FROM file_fts JOIN file f ON f.file_id = file_fts.rowid"
            " LEFT JOIN category cat ON cat.category_id = f.category_id"
            f" WHERE file_fts MATCH ? AND {cond}"
        )
        params: list = [match, *args]
    else:
        sql = (
            "SELECT f.*, cat.path AS category FROM file f"
            " LEFT JOIN category cat ON cat.category_id = f.category_id"
            f" WHERE f.status = 'filed' AND {cond}"
        )
        params = [*args]
    if scope:
        sql += " AND f.scope = ?"
        params.append(scope)
    # values are bound parameters; their shape is checked by the API (never FTS or SQL syntax)
    if category:
        sql += " AND cat.path = ?"
        params.append(category)
    if kind:
        sql += " AND (f.ext = ? OR f.detected_type = ?)"
        params += [kind, kind]
    if year:
        sql += " AND substr(COALESCE(f.doc_date, f.received_at), 1, 4) = ?"
        params.append(year)
    sql += " ORDER BY bm25(file_fts), f.filed_at DESC" if match is not None else " ORDER BY f.filed_at DESC"
    sql += " LIMIT ?"
    params.append(max(1, min(int(limit), 50)))
    rows = db.query(sql, tuple(params))
    # second, independent check in Python: a pattern bug must never widen the result
    return [public(r) for r in rows if any(scope_matches(r["scope"], p) for p in patterns)]


# W10: files waiting for a human decision (FP 9 `/inbox`), and what `/files` lists
PENDING = ("landed", "processing", "proposed", "awaiting_confirm")


def recent(db: FilesDB, patterns: tuple[str, ...] | list[str], state: str = "filed", limit: int = 10) -> dict:
    """{'results': newest files in `state` ('filed' or 'pending'), 'pending': count waiting}."""
    if state not in ("filed", "pending"):
        raise ValueError("state must be filed or pending")
    cond, args = _scope_sql(patterns)
    statuses = ("filed",) if state == "filed" else PENDING
    marks = ",".join("?" * len(statuses))
    order = "f.filed_at DESC" if state == "filed" else "f.received_at DESC"
    rows = db.query(
        "SELECT f.*, cat.path AS category FROM file f LEFT JOIN category cat ON cat.category_id ="
        f" f.category_id WHERE f.status IN ({marks}) AND {cond} ORDER BY {order}, f.file_id DESC LIMIT ?",
        (*statuses, *args, max(1, min(int(limit), 50))),
    )
    n = db.one(
        f"SELECT COUNT(*) AS n FROM file f WHERE f.status IN ({','.join('?' * len(PENDING))}) AND {cond}",
        (*PENDING, *args),
    )
    return {
        "results": [public(r) for r in rows if any(scope_matches(r["scope"], p) for p in patterns)],
        "pending": int(n["n"]) if n else 0,
    }


def categories(db: FilesDB) -> list[dict]:
    """Every approved category (top level first), for pickers."""
    return [
        {"path": r["path"], "label_en": r["label_en"], "label_es": r["label_es"], "level": r["level"]}
        for r in db.query("SELECT * FROM category ORDER BY level, path")
    ]


def get(db: FilesDB, file_id: int, patterns: tuple[str, ...] | list[str]) -> dict | None:
    r = db.one(
        "SELECT f.*, cat.path AS category FROM file f LEFT JOIN category cat ON cat.category_id ="
        " f.category_id"
        " WHERE f.file_id = ?",
        (file_id,),
    )
    if r is None or not any(scope_matches(r["scope"], p) for p in patterns):
        return None
    out = public(r)
    out["tags"] = [
        t[0]
        for t in db.query(
            "SELECT t.name FROM file_tag ft JOIN tag t ON t.tag_id = ft.tag_id WHERE ft.file_id = ?"
            " ORDER BY t.name",
            (file_id,),
        )
    ]
    return out


PUBLIC_FIELDS = (
    "file_id",
    "scope",
    "sha256",
    "size",
    "mime",
    "detected_type",
    "ext",
    "type_mismatch",
    "original_name",
    "title",
    "summary",
    "doc_date",
    "category",
    "subfolder",
    "final_path",
    "status",
    "sensitivity",
    "encrypted",
    "confidence",
    "classified_by",
    "received_at",
    "landed_at",
    "filed_at",
    "last_error",
    "hold_reason",  # W18: 'encryption_unavailable' while kept in the inbox for the key
)


def public(r) -> dict:
    """The fields a caller may see (no staging or inbox paths; full text is never returned here).
    Title, dates and summary are allowed for sensitive files too (FP 8.2)."""
    keys = r.keys()
    out = {k: r[k] for k in PUBLIC_FIELDS if k in keys}
    # review fix wave B (1): a held file is stored as `failed` + hold_reason; callers see `held`
    if out.get("status") == "failed" and out.get("hold_reason"):
        out["status"] = "held"
    return out


def link_matter(db: FilesDB, file_id: int, matter_id: int, patterns) -> dict | None:
    """W21 (PA 8.2): tag a file `matter:<id>` so `/find` and `/matter <id>` reach the same files.
    None when the file is not visible to the caller (same 404 rule as `get`). Idempotent. Source
    'rule' = set by code, not by a model or a person (files.sqlite has no other value for it and
    W21 adds no migration)."""
    if not isinstance(matter_id, int) or isinstance(matter_id, bool) or not 0 < matter_id < 10**9:
        raise ValueError("bad matter id")
    name = f"matter:{matter_id}"
    with db.tx() as c:
        f = c.execute("SELECT scope FROM file WHERE file_id = ?", (int(file_id),)).fetchone()
        if f is None or not any(scope_matches(f["scope"], p) for p in patterns):
            return None
        c.execute("INSERT INTO tag (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,))
        tid = c.execute("SELECT tag_id FROM tag WHERE name = ?", (name,)).fetchone()[0]
        cur = c.execute(
            "INSERT OR IGNORE INTO file_tag (file_id, tag_id, source) VALUES (?, ?, 'rule')",
            (int(file_id), tid),
        )
        if cur.rowcount:
            reindex(c, int(file_id))  # a filed file is searchable by its new tag at once
    return {"file_id": int(file_id), "tag": name, "added": bool(cur.rowcount)}
