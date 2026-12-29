"""New top-level categories, approved by a human (FP section 9 "New top-level", W10).

The pipeline never creates a category on its own (FP section 7): a verdict with an unknown one
becomes `needs_category_approval`. The caller (the personal bot's [Approve] button) relays the
owner's approval here. Only a single lowercase word is accepted (the same grammar as the 12
approved ones); subcategories are not created this way (FP decision 3: subfolders are the
`<subject>` level, built by code).
"""

from __future__ import annotations

from agent_harbor.files.callers import Caller
from agent_harbor.files.paths import CATEGORY_RE
from agent_harbor.files.store import FilesDB

MAX_LABEL = 40


class CategoryError(ValueError):
    pass


def approve(db: FilesDB, caller: Caller, path: str, label_es: str | None = None) -> dict:
    """Create (or confirm) top-level category `path`. Idempotent: an existing category is returned
    unchanged. Returns {'path', 'created'}."""
    if not isinstance(path, str) or not CATEGORY_RE.match(path):
        raise CategoryError("a category is one lowercase word (letters and hyphens)")
    label_en = path.replace("-", " ").capitalize()[:MAX_LABEL]
    les = (label_es or "").strip()[:MAX_LABEL] or label_en.lower()
    now = db.now()
    who = f"human:{caller.name}"
    with db.tx() as c:
        row = c.execute("SELECT category_id FROM category WHERE path = ?", (path,)).fetchone()
        if row is not None:
            return {"path": path, "created": False}
        c.execute(
            "INSERT INTO category (path, parent_id, level, label_en, label_es, default_sensitivity,"
            " created_by, approved_by, approved_at) VALUES (?, NULL, 1, ?, ?, 'normal', ?, ?, ?)",
            (path, label_en, les, who, who, now),
        )
    return {"path": path, "created": True}
