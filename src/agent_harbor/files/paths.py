"""Scopes and every HomeData path of the pipeline, built by code only (FP sections 3.3, 4, 7).

No path component ever comes from model text or a caller as-is: scopes are validated against a
fixed grammar, categories must exist in the catalog, subjects follow FP decision 3's rule, and
names are slugged to ASCII. Every result is a relative POSIX path under `agent-harbor/` and is
checked again for `..` and absolute parts before use (homedata.HomeData.path).

Layout (relative to the HomeData mount):
  agent-harbor/<scope dir>/library/<category>/[<subject>/]<YYYY>/<YYYY-MM-DD>_<title-slug>_<sha8>.<ext>
  agent-harbor/inbox/<scope dir>/<YYYY-MM-DD>/<file_id>-<safe-name>
  agent-harbor/inbox/_trash/<scope dir>/<YYYY-MM-DD>/<file_id>-<safe-name>
Scope dirs: personal -> personal; project:<slug> -> projects/<slug>;
            family/shared -> family/shared; family/private/<name> -> family/private/<name>.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from pathlib import PurePosixPath

from agent_harbor.files.settings import HOMEDATA_ROOT_REL

_SLUG_PART = r"[a-z0-9]+(?:-[a-z0-9]+)*"
SCOPE_RE = re.compile(rf"^(?:personal|project:{_SLUG_PART}|family/shared|family/private/{_SLUG_PART})$")
SCOPE_PATTERN_RE = re.compile(
    rf"^(?:personal|project:(?:\*|{_SLUG_PART})|family/shared|family/private/(?:\*|{_SLUG_PART})|family/\*)$"
)
CATEGORY_RE = re.compile(r"^[a-z][a-z-]{1,30}$")
SUBJECT_RE = re.compile(rf"^{_SLUG_PART}$")
SUBJECT_MAX = 60
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EXT_RE = re.compile(r"^[a-z0-9]{1,10}$")


class BadPath(ValueError):
    """A scope, category, subject or name that does not follow the rules."""


def validate_scope(scope: str) -> str:
    if not isinstance(scope, str) or len(scope) > 80 or not SCOPE_RE.match(scope):
        raise BadPath(f"invalid scope {scope!r}")
    return scope


def validate_scope_pattern(pattern: str) -> str:
    if not isinstance(pattern, str) or len(pattern) > 80 or not SCOPE_PATTERN_RE.match(pattern):
        raise BadPath(f"invalid scope pattern {pattern!r}")
    return pattern


def scope_matches(scope: str, pattern: str) -> bool:
    """Exact match, or a trailing `*` that matches one slug after `project:` / `family/...`."""
    if pattern.endswith("*"):
        prefix = pattern[:-1]
        rest = scope[len(prefix) :]
        return (
            scope.startswith(prefix)
            and bool(rest)
            and bool(re.fullmatch(_SLUG_PART + r"(?:/" + _SLUG_PART + ")*", rest))
        )
    return scope == pattern


def scope_allowed(scope: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(scope_matches(scope, p) for p in patterns)


def scope_dir(scope: str) -> PurePosixPath:
    validate_scope(scope)
    if scope == "personal":
        return PurePosixPath("personal")
    if scope.startswith("project:"):
        return PurePosixPath("projects", scope.split(":", 1)[1])
    return PurePosixPath(scope)  # family/shared, family/private/<name>


def slug(text: str, max_len: int = 60) -> str:
    """Lowercase ASCII words joined by hyphens ('Facturación Octubre' -> 'facturacion-octubre')."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    t = t[:max_len].rstrip("-")
    return t


def ext_of(name: str) -> str:
    suffix = PurePosixPath(name or "").suffix.lower().lstrip(".")
    return suffix if EXT_RE.match(suffix) else ""


def safe_name(original: str) -> str:
    """A file-system-safe ASCII version of the caller's file name; never empty, never hidden."""
    base = PurePosixPath((original or "").replace("\\", "/")).name
    ext = ext_of(base)
    stem = base[: -(len(ext) + 1)] if ext else base
    s = slug(stem, 80) or "file"
    return f"{s}.{ext}" if ext else s


def validate_subject(subject: str | None) -> str | None:
    """FP decision 3: `<subject>` is an institution, person, asset or trip, lowercase ASCII with
    hyphens; one level only (the year level is added by code)."""
    if subject in (None, ""):
        return None
    if not isinstance(subject, str) or len(subject) > SUBJECT_MAX or not SUBJECT_RE.match(subject):
        raise BadPath(f"invalid subfolder {subject!r} (lowercase ASCII words joined by hyphens)")
    return subject


def validate_date(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise BadPath(f"invalid date {value!r} (YYYY-MM-DD)")
    try:
        date.fromisoformat(value)
    except ValueError as e:
        raise BadPath(f"invalid date {value!r}") from e
    return value


def _root(scope: str) -> PurePosixPath:
    return PurePosixPath(HOMEDATA_ROOT_REL) / scope_dir(scope)


def library_root(scope: str) -> PurePosixPath:
    return _root(scope) / "library"


def destination(
    scope: str,
    category_path: str,
    subject: str | None,
    when: str,
    title: str | None,
    sha256: str,
    ext: str,
) -> PurePosixPath:
    """The filed path (FP section 7 step 2). `category_path` must be a catalog category."""
    if not CATEGORY_RE.match(category_path or ""):
        raise BadPath(f"invalid category {category_path!r}")
    validate_subject(subject)
    validate_date(when)
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise BadPath("invalid sha256")
    if ext and not EXT_RE.match(ext):
        raise BadPath(f"invalid extension {ext!r}")
    d = library_root(scope) / category_path
    if subject:
        d = d / subject
    d = d / when[:4]
    name = f"{when}_{slug(title or '', 60) or 'file'}_{sha256[:8]}"
    return d / (f"{name}.{ext}" if ext else name)


def meta_path(final: PurePosixPath) -> PurePosixPath:
    """`<stem>.meta.json` next to the filed file (FP section 7 step 4)."""
    return final.with_name(final.stem + ".meta.json")


def inbox_path(scope: str, day: str, file_id: int, safe: str, trash: bool = False) -> PurePosixPath:
    validate_date(day)
    base = PurePosixPath(HOMEDATA_ROOT_REL) / "inbox"
    if trash:
        base = base / "_trash"
    return base / scope_dir(scope) / day / f"{int(file_id)}-{safe}"
