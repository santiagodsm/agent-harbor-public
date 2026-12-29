"""Routing new reminders to the right list (the design notes, 5A.3; task 0089 A2c).

Engine op `reminder_add(text, list_hint?, category_hint?, due?, list_id?)`, chat and act sessions
only. The coordinator (this module, plain code, no model, never runs harbor-mac) resolves the
list in this order:
  1. `list_id`: his answer to the "which list?" question (the item's words become a keyword of
     that list, so the next "milk" goes straight there);
  2. a list he named (`list_hint`, matched to the data map by name);
  3. a keyword match in `data_map` (the item's words against each list's learned keywords; an
     exact keyword beats a word match);
  4. the category the session passed (`category_hint`);
  5. the default list (role `default` of the targets file, as today).
Two equally good candidates -> ONE button question (act.Ambiguous), never a guess.

Who may write where:
- role `default` and `family` lists: as today (hand-written targets file). `family` follows the
  shared-list rules.
- any other mapped list: only after his tap on "Should I add things to Super from now on?"
  (setting `reminders.list.<slug>.write`, A4a's propose/tap; the item waits and is added after
  his Yes, dropped after No or expiry). iCloud lists only; others stay read-only.
- shared lists (data map `shared` yes or unknown, and `family`): tell with [Undo], no links, no
  notes (the op has no notes at all). No daily count limit on any list (task 0143b).

The write itself runs on the mini worker (worker/engine_list_routing.py): one small task per
item (capability_class `list_routing`, prompt = a JSON spec, no item text), `harbor-mac rem
create --target <role|slug> --url harbor://action/<key>`. On completion Pilot says "Added milk to
Super." with [Undo]; [Undo] queues `rem complete` of that one item (the helper only touches items
carrying Shelly's harbor:// URL).

harbor-mac 1.4 (`extra` lists) and the targets file: helper 1.3.1 refuses ANY unknown key in the
targets file and then refuses every calendar and reminder write (`targets_not_configured`). So the
`extra` section is written ONLY when the installed helper is >= 1.4.0. The coordinator learns the
version without running the helper (CLAUDE.md Rule 1 keeps harbor-mac on the worker): it reads
CFBundleShortVersionString from the Info.plist that build.sh embeds in the binary
(__TEXT,__info_plist; `harbor-mac version` prints the same constant, a test pins both), the way
scripts/install-harbor-mac.sh inspects the binary without running it. With an older helper: no
`extra` is written (and a stale one is removed, so a rollback to 1.3.1 keeps every write
working), and an item for an extra list goes to the default list with a clear note.

Switch `list_routing` (awareness.json): off -> reminder_add is "not available yet" and unlisted,
exactly as before this package; nothing is added to the targets file.

Honest limit: the targets file is a guardrail, like the other config files (same macOS user).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unicodedata
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("agent_harbor.awareness.list_routing")

SWITCH = "list_routing"
OP = "reminder_add"
CLASS = "list_routing"  # task.capability_class of the worker steps
SPEC_KEY = "list_routing"  # task.prompt = {"list_routing": "write"|"undo", ...}
MODE = "list_routing"  # lease engine mode (worker/daemon.py routes it to engine_list_routing)
OUT_KIND = "engine"  # outbound_message.kind (= engine.act.OUT_KIND)
MIN_HELPER = (1, 4, 0)
TARGETS_FILE = "harbor-mac-targets.json"
TARGETS_MAX_BYTES = 16 * 1024  # = harbor-mac 1.4 TARGETS_MAX_BYTES
MAX_EXTRA = 30  # = harbor-mac MAX_EXTRA_LISTS
SLUG_RE = re.compile(r"[a-z0-9-]{1,24}")
ROLES = ("default", "family")
MAX_TEXT = 200
ALLOWED_ORIGINS = ("words", "chat")  # design 5A.2: chat and act sessions (his own requests)
REJECT_MEMORY_DAYS = 30  # a "No" to a list is not asked again for 30 days
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)


def setting_key(slug: str) -> str:
    return f"reminders.list.{slug}.write"


_SETTING_RE = re.compile(r"reminders\.list\.([a-z0-9-]{1,24})\.write")


# ---- switch-gated availability (ops.available / EngineDesk.call read AVAILABLE_OPS) -------------


def _switch_on() -> bool:
    from agent_harbor.awareness import switches as SW

    return SW.enabled(SWITCH)


class _SwitchedOps:
    """`reminder_add` is available only while the switch is on: off = today's behaviour (the op is
    "not available yet" and not listed to any model)."""

    def __contains__(self, op) -> bool:
        return op == OP and _switch_on()

    def __iter__(self):
        return iter((OP,) if _switch_on() else ())

    def __len__(self) -> int:
        return 1 if _switch_on() else 0


AVAILABLE_OPS = _SwitchedOps()
PREVIEW_KINDS: frozenset[str] = frozenset()


class ReminderAddArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(
        default="",
        max_length=400,
        description="The item as he said it, short: 'milk', 'pay the gardener'. No links or notes.",
    )
    list_hint: str | None = Field(
        default=None, max_length=80, description="The list he named, if he named one ('Super')."
    )
    category_hint: (
        Literal[
            "grocery",
            "shopping",
            "todo",
            "work",
            "family",
            "kids_school",
            "travel",
            "health",
            "appointments",
            "other",
        ]
        | None
    ) = Field(default=None, description="What kind of item it is, when no list is named.")
    due: str | None = Field(
        default=None, max_length=40, description="YYYY-MM-DD, or a date-time with offset."
    )
    list_id: int | None = Field(
        default=None,
        ge=1,
        description="The list he picked when asked 'which list?' (the id in the option).",
    )
    undo: int | None = Field(default=None, ge=1, description="Internal: the [Undo] button only.")


ARGS: dict = {OP: ReminderAddArgs}


# ---- small helpers ----------------------------------------------------------------------------------


def fold(s: str) -> str:
    """Lower case, accents off ('Farmacía' -> 'farmacia')."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch)).casefold().strip()


def slug_for(name: str) -> str | None:
    """The helper slug of a list name: 'Super' -> 'super', 'Ferretería y casa' -> 'ferreteria-y-casa'
    ([a-z0-9-]{1,24}, never a role name)."""
    s = re.sub(r"[^a-z0-9]+", "-", fold(name).encode("ascii", "ignore").decode()).strip("-")
    s = s[:24].strip("-")
    if not s:
        return None
    if s in ROLES:
        s = (s[:19] + "-list").strip("-")
    return s if SLUG_RE.fullmatch(s) else None


def _stem(w: str) -> str:
    w = fold(w)
    for suf in ("es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(fold(text))}


def clean_text(text: str, shared: bool) -> str:
    """Item text is T3-grade data: control characters out, spaces collapsed, at most 200 chars;
    on a shared list every link is removed too (the Family rule)."""
    from agent_harbor.engine.executor import strip_urls

    t = " ".join(_CTRL.sub(" ", str(text or "")).split())
    if shared:
        t = strip_urls(t)
    return t[:MAX_TEXT].strip()


def _due(v: str | None, today: date) -> str | None:
    if v is None or not str(v).strip():
        return None
    s = str(v).strip()
    try:
        if len(s) == 10:
            d = date.fromisoformat(s)
            if d < today:
                raise ValueError("the due date is in the past")
            return s
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(str(e) if "past" in str(e) else "due must be YYYY-MM-DD or a date-time") from None
    if dt.tzinfo is None:
        raise ValueError("a due time needs its offset (harbor-mac refuses ambiguous local times)")
    if dt.date() < today:
        raise ValueError("the due date is in the past")
    return dt.isoformat()


def _tz(co) -> str:
    from agent_harbor.engine.jobs import local_tz_name

    return getattr(co.cfg, "matters_tz", "") or local_tz_name()


def _person(db, scope: str) -> str | None:
    from agent_harbor import profile as PF

    with db.tx() as c:
        return PF.person_of_scope(c, scope)


def _j(text) -> dict:
    try:
        v = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


# ---- the helper version and the targets file (coordinator side, no helper run) -----------------------


def helper_path(cfg) -> Path:
    return Path(cfg.home) / "libexec" / "harbor-mac"


def targets_path(cfg) -> Path:
    return Path(cfg.home) / "config" / TARGETS_FILE


_PLIST_VERSION = re.compile(
    rb"<key>CFBundleShortVersionString</key>\s*<string>([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})</string>"
)
_VERSION_CACHE: dict[str, tuple] = {}


def helper_version(path: Path) -> tuple[int, int, int] | None:
    """The installed helper's version, read from the Info.plist embedded in the binary (the same
    value `harbor-mac version` reports), or None when there is no regular file or no plist. The
    binary is never run. Cached per (inode, size, mtime): a swap is seen at the next call."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    import stat as S

    if not S.S_ISREG(st.st_mode) or st.st_size > 64 * 1024 * 1024:
        return None
    sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _VERSION_CACHE.get(str(path))
    if hit and hit[0] == sig:
        return hit[1]
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    m = _PLIST_VERSION.search(data)
    ver = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    _VERSION_CACHE[str(path)] = (sig, ver)
    return ver


def helper_ready(cfg) -> bool:
    v = helper_version(helper_path(cfg))
    return v is not None and v >= MIN_HELPER


def read_targets(path: Path) -> dict | None:
    """The targets file as the helper would accept it (regular file of this user, not group/world
    writable, at most 16 KiB, a JSON object with a reminders object), else None. Read only."""
    import stat as S

    try:
        st = os.lstat(path)
        if not S.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            return None
        if st.st_size > TARGETS_MAX_BYTES:
            return None
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("reminders"), dict):
        return None
    return obj


def _role_names(tg: dict | None) -> dict[str, str]:
    rem = (tg or {}).get("reminders") or {}
    return {r: rem[r] for r in ROLES if isinstance(rem.get(r), str)}


def _extra(tg: dict | None) -> dict[str, str]:
    ex = ((tg or {}).get("reminders") or {}).get("extra")
    return dict(ex) if isinstance(ex, dict) else {}


def _good_name(name) -> bool:
    return isinstance(name, str) and bool(name.strip()) and len(name) <= 200 and not _CTRL.search(name)


def allowed_slugs(c, person: str, scope: str) -> set[str]:
    """Lists he made writable by his tap (setting rows `reminders.list.<slug>.write` = true)."""
    rows = c.execute(
        "SELECT key, value FROM setting WHERE person=? AND scope=? AND key LIKE 'reminders.list.%.write'",
        (person, scope),
    ).fetchall()
    out = set()
    for r in rows:
        m = _SETTING_RE.fullmatch(r["key"])
        try:
            v = json.loads(r["value"])
        except (TypeError, ValueError):
            continue
        if m and v is True:
            out.add(m.group(1))
    return out


def _reminder_rows(c, person: str, scope: str) -> list:
    return c.execute(
        "SELECT * FROM data_map WHERE person=? AND scope=? AND source='reminders' ORDER BY map_id",
        (person, scope),
    ).fetchall()


def desired_extra(c, person: str, scope: str, tg: dict | None) -> dict[str, str]:
    """slug -> list name for the `extra` section: mapped iCloud lists he allowed, not a role list,
    a valid name, each name and slug once, at most 30 (by slug)."""
    allowed = allowed_slugs(c, person, scope)
    roles = set(_role_names(tg).values())
    by_slug: dict[str, list] = {}
    for r in _reminder_rows(c, person, scope):
        s = slug_for(r["name"])
        if (
            s
            and s in allowed
            and r["account"] == "iCloud"
            and _good_name(r["name"])
            and r["name"] not in roles
        ):
            by_slug.setdefault(s, []).append(r)
    out = {}
    for s in sorted(by_slug):
        names = {r["name"] for r in by_slug[s]}
        if len(names) == 1 and next(iter(names)) not in out.values():  # one list per slug
            out[s] = next(iter(names))
    return dict(list(out.items())[:MAX_EXTRA])


def _write_atomic(path: Path, obj: dict) -> None:
    """Same directory temp file, mode 0600, fsync, rename (atomic for the helper's reader)."""
    body = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    if len(body.encode("utf-8")) > TARGETS_MAX_BYTES:
        raise ValueError("targets file would exceed 16 KiB")
    fd, tmp = tempfile.mkstemp(prefix=".harbor-mac-targets.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sync_targets(co, person: str, scope: str, *, routing_on: bool = True) -> str:
    """Bring the targets file's `reminders.extra` in line with his taps. Writes ONLY the extra
    section and ONLY when the installed helper is >= 1.4.0; with an older helper a present extra
    section is removed (1.3.1 refuses every write while it is there). Never creates the file and
    never touches `default`, `family` or the calendars. Returns a short state word."""
    path = targets_path(co.cfg)
    tg = read_targets(path)
    if tg is None:
        return "no_targets_file"
    ver = helper_version(helper_path(co.cfg))
    have = (tg.get("reminders") or {}).get("extra")
    with co.db.tx() as c:
        want = desired_extra(c, person, scope, tg)
        _mirror_writable(c, person, scope, want)
    if ver is None:
        return "helper_unknown"  # no binary or no plist: change nothing
    if ver < MIN_HELPER:
        if have is None:
            return "helper_old"
        want = {}  # rollback safety: an extra section would break every write of 1.3.x
    elif not routing_on:
        return "switch_off"
    if (have if isinstance(have, dict) else None) == (want or None):
        return "in_sync"
    new = dict(tg)
    rem = dict(tg["reminders"])
    if want:
        rem["extra"] = want
    else:
        rem.pop("extra", None)
    new["reminders"] = rem
    try:
        _write_atomic(path, new)
    except (OSError, ValueError) as e:
        log.warning("list routing: targets file not updated: %s", e)
        return "write_failed"
    co.db.audit(
        "coordinator",
        "list_routing.targets",
        "ok",
        metadata={"person": person, "scope": scope, "extra": sorted(want), "helper": ".".join(map(str, ver))},
    )
    return "written" if want else "removed"


def _mirror_writable(c, person: str, scope: str, want: dict[str, str]) -> None:
    """data_map.writable / role mirror his taps (shown by data_map_show; the setting decides)."""
    for r in _reminder_rows(c, person, scope):
        s = slug_for(r["name"])
        w, role = ("create", s) if s in want and want[s] == r["name"] else ("no", None)
        if r["writable"] != w or r["role"] != role:
            c.execute("UPDATE data_map SET writable=?, role=? WHERE map_id=?", (w, role, r["map_id"]))


# ---- resolution -------------------------------------------------------------------------------------


def _keywords(row) -> list[str]:
    try:
        kw = json.loads(row["keywords"] or "[]")
    except (TypeError, ValueError):
        return []
    return [str(k) for k in kw if isinstance(k, str)] if isinstance(kw, list) else []


def score(row, text: str) -> int:
    """How well an item fits a list by its learned keywords: 3 for the whole item as a keyword,
    plus 1 per item word that is a keyword word."""
    kws = _keywords(row)
    whole = fold(text)
    s = 3 if whole and any(fold(k) == whole for k in kws) else 0
    item = _words(text)
    kwords = set().union(*(_words(k) for k in kws)) if kws else set()
    return s + len(item & kwords)


def resolve(rows, text: str, list_hint: str | None, category_hint: str | None, list_id: int | None):
    """('row', row, how) | ('ambiguous', [rows], how) | ('default', None, how).
    Raises LookupError when he named a list that is not in the map."""
    if list_id is not None:
        hit = [r for r in rows if int(r["map_id"]) == int(list_id)]
        if not hit:
            raise LookupError(f"no list {list_id} in the map")
        return "row", hit[0], "picked"
    if list_hint:
        h = fold(list_hint)
        hit = [r for r in rows if fold(r["name"]) == h] or [
            r for r in rows if slug_for(r["name"]) == slug_for(h)
        ]
        if not hit:
            raise LookupError(f"no list named {list_hint!r} in the map (data_map_show lists them)")
        icloud = [r for r in hit if r["account"] == "iCloud"]
        hit = icloud or hit
        return ("row", hit[0], "named") if len(hit) == 1 else ("ambiguous", hit, "named")
    scored = sorted(((score(r, text), r) for r in rows), key=lambda x: -x[0])
    scored = [(s, r) for s, r in scored if s > 0]
    if scored:
        top = scored[0][0]
        best = [r for s, r in scored if s == top]
        return ("row", best[0], "keyword") if len(best) == 1 else ("ambiguous", best[:4], "keyword")
    if category_hint:
        hit = [r for r in rows if r["category"] == category_hint]
        if len(hit) == 1:
            return "row", hit[0], "category"
        if len(hit) > 1:
            return "ambiguous", hit[:4], "category"
    return "default", None, "default"


def _learn_keyword(c, row, text: str) -> None:
    """His answer to 'which list?' adds the item as a keyword of the list he picked."""
    from agent_harbor.awareness.data_map import MAX_KEYWORDS, clean_keywords

    kws = _keywords(row)
    word = fold(text)
    if not word or any(fold(k) == word for k in kws):
        return
    new = clean_keywords([word, *kws], cap=MAX_KEYWORDS)
    if new != kws:
        c.execute(
            "UPDATE data_map SET keywords=?, updated_at=? WHERE map_id=?",
            (json.dumps(new, ensure_ascii=False), _now(c), row["map_id"]),
        )


def _now(c) -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---- the engine op ----------------------------------------------------------------------------------


def engine_op(desk, ctx, op: str, a):
    """reminder_add: returns the plan dict EngineDesk._perform takes. Refused / Ambiguous /
    the settings card are raised or planned here; nothing reaches harbor-mac from this process."""
    from agent_harbor.engine.act import Ambiguous, Refused

    if op != OP:
        raise Refused(f"{op} is not a list routing operation")
    db = desk.db
    # task 0094 (A4b x A2c): his reminder-write setting is checked before anything is written
    # (the item, its undo, a learned keyword, the targets file, a worker step)
    _check_write_access(db, _person(db, ctx.scope), ctx.scope)
    if a.undo is not None:
        return _plan_undo(desk, ctx, a.undo)
    if ctx.origin not in ALLOWED_ORIGINS:
        raise Refused("reminder_add is only for Owner's own requests in a chat (not jobs or hand-offs)")
    person = _person(db, ctx.scope)
    if person is None:
        raise Refused(f"no person for scope {ctx.scope}")
    co = desk.co
    tz = _tz(co)
    now = db.clock()
    tg = read_targets(targets_path(co.cfg))
    roles = _role_names(tg)
    with db.tx() as c:
        rows = list(_reminder_rows(c, person, ctx.scope))
    try:
        kind, hit, how = resolve(rows, a.text, a.list_hint, a.category_hint, a.list_id)
    except LookupError as e:
        # a role list he named that the map does not have (yet): still his default/family list
        role = next((r for r, n in roles.items() if a.list_hint and fold(n) == fold(a.list_hint)), None)
        if role is None:
            raise Refused(str(e)) from None
        kind, hit, how = ("default", None, "named") if role == "default" else ("role", role, "named")
    if kind == "ambiguous":
        raise Ambiguous(
            "list", clean_text(a.text, True)[:80] or "this item", [(int(r["map_id"]), r["name"]) for r in hit]
        )
    try:
        due = _due(a.due, now.astimezone(ZoneInfo(tz)).date())
    except ValueError as e:
        raise Refused(str(e)) from None
    # the target: a role list (as today) or an extra list by slug
    if hit is None:
        target, name, shared, row = "default", roles.get("default") or "your default list", False, None
    elif kind == "role":  # the family list by name, not in the map
        target, name, shared, row = hit, roles[hit], True, None
    else:
        row = hit
        name = row["name"]
        role = next((r for r, n in roles.items() if n == name), None)
        if row["account"] != "iCloud" and role is None:
            raise Refused(f"{name} is not an iCloud list ({row['account']}); I can only read it")
        if role is not None:
            target, shared = role, role == "family" or row["shared"] == "yes"
        else:
            slug = slug_for(name)
            if slug is None:
                raise Refused(f"{name} has no usable short name for the helper")
            target, shared = slug, row["shared"] in ("yes", "unknown")
    title = clean_text(a.text, shared)
    if not title:
        raise Refused("the item is empty")
    if row is not None and how == "picked" and ctx.origin in ALLOWED_ORIGINS:
        with db.tx() as c:
            _learn_keyword(c, row, title)
    payload = {
        "title": title,
        "list": name,
        "target": target,
        "map_id": int(row["map_id"]) if row is not None else None,
        "shared": shared,
        "due": due,
        "how": how,
        "key": f"ra-{uuid.uuid4().hex}",  # the item's harbor://action/<key>
        "person": person,
    }
    # an extra list he has not allowed yet: the setting card first (design 5A.2, 7.2)
    if target not in ROLES:
        with db.tx() as c:
            ok = target in allowed_slugs(c, person, ctx.scope)
        if not ok:
            return _plan_ask_setting(desk, ctx, person, payload)

    def run():
        data = _route_and_queue(co, ctx.scope, ctx.caller, person, payload, ctx.conversation_id)
        return _queued_text(payload, data), data, None, f"list:{payload['target']}"

    # "silent" here: the tell line with [Undo] is posted when the worker reports the item written
    # (on_complete), so he never sees "Added" for something that failed.
    return {"payload": payload, "target": f"list:{target}", "decision": "silent", "run": run}


WRITES_OFF = "reminder writes are off (setting access.reminders.write); nothing was added or changed"


def _check_write_access(db, person: str | None, scope: str) -> None:
    """Refused when `access.reminders.write` is false for (person, scope) (task 0094, A4b design
    7.4). The same effective view the lease snapshot carries (`access.build`): no row = the
    registry default (true), so round-1 behaviour is unchanged. No person: left to the caller's
    own refusal."""
    from agent_harbor.awareness import access as ACC
    from agent_harbor.engine.act import Refused

    if person is None:
        return
    with db.tx() as c:
        values = ACC.build(c, person, ACC.settings_scope(person, scope))["values"]
    if values.get("access.reminders.write") is False:
        raise Refused(WRITES_OFF)


def _queued_text(payload: dict, data: dict) -> str:
    if data.get("note"):
        return f"Adding {payload['title']} to {data['list']} ({data['note']})."
    return f"Adding {payload['title']} to {data['list']}; Pilot confirms with [Undo] when it is in."


def _route_and_queue(co, scope: str, caller: str, person: str, payload: dict, conversation_id) -> dict:
    """Decide the effective target (an extra list needs helper 1.4 and its slug in the file, else
    the default list with a note) and queue the worker step. Returns the action's result data."""
    target, name, note = payload["target"], payload["list"], ""
    if target not in ROLES:
        sync_targets(co, person, scope, routing_on=True)
        tg = read_targets(targets_path(co.cfg))
        if not helper_ready(co.cfg) or _extra(tg).get(target) != name:
            roles = _role_names(tg)
            note = (
                f"not {name} yet: writing to {name} needs the harbor-mac 1.4 update"
                if not helper_ready(co.cfg)
                else f"not {name}: {name} is not in the helper's list file yet"
            )
            target, name = "default", roles.get("default") or "your default list"
    tid = _queue(co, "write", scope, caller, person, payload["key"])
    return {
        "write": "queued",
        "target": target,
        "list": name,
        "note": note,
        "task_id": tid,
        "conversation_id": conversation_id,
    }


def _queue(
    co, step: str, scope: str, caller: str, person: str, key: str, action_id: int | None = None
) -> int:
    """One worker step (mini, engine capability, no model). Its prompt is a small JSON spec, never
    the item text (the lease reads the action row)."""
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    db = co.db
    spec = {SPEC_KEY: step, "key": key, "scope": scope, "caller": caller, "person": person}
    if action_id is not None:
        spec["action_id"] = int(action_id)
    chat = int(co.cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=CLASS)
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    return tid


def _action_by_key(c, key: str):
    return c.execute(
        "SELECT * FROM engine_action WHERE type=? AND json_extract(payload, '$.key')=?"
        " ORDER BY action_id LIMIT 1",
        (OP, key),
    ).fetchone()


def _set_data(c, action_id: int, **changes) -> dict:
    row = c.execute("SELECT result FROM engine_action WHERE action_id=?", (action_id,)).fetchone()
    result = _j(row["result"] if row else None)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    data.update(changes)
    result["data"] = data
    c.execute(
        "UPDATE engine_action SET result=?, updated_at=? WHERE action_id=?",
        (json.dumps(result, sort_keys=True, ensure_ascii=False), _now(c), action_id),
    )
    return result


# ---- the per-list setting card ------------------------------------------------------------------------


def _plan_ask_setting(desk, ctx, person: str, payload: dict) -> dict:
    from agent_harbor.awareness import settings as ST
    from agent_harbor.engine.act import Refused

    db = desk.db
    slug, name = payload["target"], payload["list"]
    key = setting_key(slug)
    with db.tx() as c:
        last = c.execute(
            "SELECT * FROM setting_change WHERE person=? AND scope=? AND key=?"
            " ORDER BY change_id DESC LIMIT 1",
            (person, ctx.scope, key),
        ).fetchone()
    now = db.clock()
    if last is not None and last["status"] == "rejected":
        decided = last["decided_at"] or last["created_at"]
        from agent_harbor.db.repository import parse_iso

        if (now - parse_iso(decided)).days < REJECT_MEMORY_DAYS:
            raise Refused(f"Owner said no to adding things to {name}; not added (name another list)")
    pending = last if last is not None and last["status"] == "pending" else None
    uid = min(ST.approvers(db, person, ctx.scope), default=None)
    requested_by = f"telegram:{uid}" if ctx.by_owner and uid is not None else ctx.caller

    def run():
        row = pending
        posted = False
        if row is None:
            try:
                row = ST.propose(
                    db, person, ctx.scope, key, True, requested_by=requested_by, origin=ctx.origin
                )
            except ValueError as e:
                raise Refused(str(e)) from None
            conv = db.conversation(ctx.conversation_id) if ctx.conversation_id else None
            if conv is not None:
                post_list_card(
                    db, row, name, conv["chat_id"], conv["message_thread_id"] or None, conv["conversation_id"]
                )
                posted = True
        data = {
            "write": "pending_setting",
            "change_id": int(row["change_id"]),
            "target": payload["target"],
            "list": name,
            "conversation_id": ctx.conversation_id,
            "card_posted": posted,
        }
        text = (
            f'Asked Owner: "Should I add things to {name} from now on?". {payload["title"]} is not '
            f"added yet; it goes into {name} as soon as he taps Yes (dropped if he says No)."
        )
        return text, data, None, f"setting_change:{row['change_id']}"

    return {"payload": payload, "target": f"list:{slug}", "decision": "silent", "run": run}


def card_text(name: str, row) -> str:
    return (
        f"Should I add things to {name} from now on? (setting {row['key']}, change #{row['change_id']}; "
        "nothing is added there unless you tap Yes; the request expires in 24 h.)"
    )


def post_list_card(db, row, name: str, chat_id: int, thread_id, conversation_id) -> int:
    """A4a's card for this one setting, worded for a list: [Yes] [No] carry A4a's own callback
    (st:a|r:<change>:<hash12>), so SettingsDesk checks the approver and the hash as for any key."""
    from agent_harbor.agents import pilot_says
    from agent_harbor.awareness import settings as ST

    h = row["payload_sha256"]
    markup = {
        "inline_keyboard": [
            [
                {"text": "Yes", "callback_data": ST.callback("a", row["change_id"], h)},
                {"text": "No", "callback_data": ST.callback("r", row["change_id"], h)},
            ]
        ]
    }
    return db.enqueue_outbound(
        chat_id,
        thread_id,
        pilot_says(card_text(name, row)),
        conversation_id,
        None,
        "settings:card",
        reply_markup=markup,
    )


# ---- [Undo] -------------------------------------------------------------------------------------------


def _plan_undo(desk, ctx, action_id: int) -> dict:
    from agent_harbor.engine.act import Refused

    if ctx.origin != "undo":
        raise Refused("undo is only the [Undo] button")
    db = desk.db
    row = db.one("SELECT * FROM engine_action WHERE action_id=?", (int(action_id),))
    if row is None or row["type"] != OP or row["scope"] != ctx.scope or row["state"] != "done":
        raise Refused(f"no routed item {action_id}")
    data = _j(row["result"]).get("data") or {}
    pl = _j(row["payload"])
    if data.get("write") != "done" or not data.get("external_id"):
        raise Refused("that item was not written, nothing to undo")
    title, name = str(pl.get("title") or "")[:80], str(data.get("list") or "the list")

    def run():
        tid = _queue(
            desk.co,
            "undo",
            row["scope"],
            row["caller"],
            str(pl.get("person") or ""),
            str(pl.get("key")),
            int(action_id),
        )
        with db.tx() as c:
            _set_data(c, int(action_id), undo_task=tid)
        return (
            f"Removing {title} from {name}.",
            {"task_id": tid, "undo_of": int(action_id)},
            None,
            f"engine_action:{action_id}",
        )

    return {
        "payload": {"undo": int(action_id)},
        "target": f"engine_action:{action_id}",
        "decision": "tell",
        "run": run,
    }


# ---- lease and completion (coordinator; inside Database.lease_next / Coordinator.on_complete) ----------


def spec_of(task_row) -> dict | None:
    try:
        if task_row["capability_class"] != CLASS:
            return None
        spec = json.loads(task_row["prompt"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if not isinstance(spec, dict) or spec.get(SPEC_KEY) not in ("write", "undo") or not spec.get("key"):
        return None
    if not all(isinstance(spec.get(k), str) and spec[k] for k in ("scope", "caller")):
        return None
    return spec


def lease(c, task_row, now: datetime | None = None) -> dict | None:
    """The lease's `engine` field for a list routing step, or None (the caller cancels the task)."""
    spec = spec_of(task_row)
    if spec is None:
        return None
    a = _action_by_key(c, str(spec["key"]))
    if a is None or a["scope"] != spec["scope"]:
        return None
    pl, data = _j(a["payload"]), _j(a["result"]).get("data") or {}
    url = f"harbor://action/{pl.get('key')}"
    base = {
        "mode": MODE,
        "action_id": int(a["action_id"]),
        "person": spec.get("person"),
        "scope": spec["scope"],
    }
    if spec[SPEC_KEY] == "write":
        if data.get("write") != "queued":
            return None
        return {
            **base,
            "op": "write",
            "title": pl.get("title"),
            "target": data.get("target") or "default",
            "due": pl.get("due"),
            "url": url,
        }
    if not data.get("external_id"):
        return None
    return {**base, "op": "undo", "external_id": data["external_id"], "url": url}


def on_complete(co, info: dict, ok: bool, result: str | None, error: str | None) -> bool:
    """Coordinator.on_complete: True when this was a list routing step (then nothing else is posted
    for it). Records the outcome on the action and posts Pilot's line. Never raises."""
    t = co.db.task(info["task_id"])
    if t is None or t["capability_class"] != CLASS:
        return False
    try:
        _complete(co, t, ok, result, error)
    except Exception:  # noqa: BLE001 - a bug here must not lose the worker's completion
        log.exception("list routing completion failed (task %s)", info["task_id"])
    return True


def _say(co, data: dict, text: str, markup: dict | None = None) -> None:
    from agent_harbor.agents import pilot_says

    cid = data.get("conversation_id")
    conv = co.db.conversation(int(cid)) if cid else None
    if conv is None:
        chat = int(co.cfg.authorized_user_id)
        conv = co.db.conversation_for(chat, None, None, "General", "mini-worker")
    co.db.enqueue_outbound(
        conv["chat_id"],
        conv["message_thread_id"] or None,
        pilot_says(text),
        conv["conversation_id"],
        None,
        OUT_KIND,
        reply_markup=markup,
    )


def _why(eff: dict) -> str:
    code, err = eff.get("code"), str(eff.get("error") or "")
    if code == 3:
        return "harbor-mac has no Reminders access (it needs the supervised setup session)"
    if err in ("targets_not_configured", "target_not_configured"):
        return "the helper's list file does not allow that list"
    if err == "target_list_missing":
        return "that list is not an iCloud list on the mini"
    return (err or "failed")[:120]


def _complete(co, t, ok: bool, result: str | None, error: str | None) -> None:
    from agent_harbor.engine import act as A

    spec = spec_of(t) or {}
    rep = _j(result).get("engine") if result else None
    rep = rep if isinstance(rep, dict) else {}
    eff = rep.get("effect") if isinstance(rep.get("effect"), dict) else {}
    db = co.db
    with db.tx() as c:
        a = _action_by_key(c, str(spec.get("key") or ""))
    if a is None:
        return
    aid = int(a["action_id"])
    pl = _j(a["payload"])
    data = _j(a["result"]).get("data") or {}
    title, name = str(pl.get("title") or "")[:120], str(data.get("list") or pl.get("list") or "the list")
    if spec.get(SPEC_KEY) == "undo":
        if ok and eff.get("state") == "done":
            with db.tx() as c:
                _set_data(c, aid, removed=True)
            _say(co, data, f"Removed {title} from {name}.")
        else:
            _say(
                co,
                data,
                f"Could not remove {title} from {name}: "
                f"{_why(eff) if eff else (error or 'failed')[:120]}. Remove it by hand.",
            )
        return
    if ok and eff.get("state") == "done" and eff.get("external_id"):
        with db.tx() as c:
            result_ = _set_data(c, aid, write="done", external_id=str(eff["external_id"])[:200])
            result_["undo"] = {"op": OP, "args": {"undo": aid}}
            c.execute(
                "UPDATE engine_action SET result=? WHERE action_id=?",
                (json.dumps(result_, sort_keys=True, ensure_ascii=False), aid),
            )
        note = f" ({data['note']})" if data.get("note") else ""
        cb = A.undo_callback(aid, a["payload_hash"])
        _say(
            co,
            data,
            f"Added {title} to {name}{note}.",
            {"inline_keyboard": [[{"text": "Undo", "callback_data": cb}]]},
        )
        return
    state = "unknown" if eff.get("code") == 5 else "failed"
    with db.tx() as c:
        _set_data(c, aid, write=state, error=str(eff.get("error") or error or "failed")[:200])
    if state == "unknown":
        _say(co, data, f"Not sure {title} reached {name} (harbor-mac timed out); check the list.")
    else:
        _say(co, data, f"Could not add {title} to {name}: {_why(eff) if eff else (error or 'failed')[:120]}.")


# ---- hook (every 60 s; coordinator maintenance) -----------------------------------------------------


def tick(co, now: datetime | None = None) -> None:
    """1. Targets file: for every person with a data map, sync `extra` (switch on) or only remove
    a stale one under an old helper (switch off: rollback safety, nothing added).
    2. Items waiting for his Yes: applied -> queued for the list; rejected/expired -> dropped."""
    on = _switch_on()
    db = co.db
    who = db.query("SELECT DISTINCT person, scope FROM data_map WHERE source='reminders'")
    for r in who:
        try:
            sync_targets(co, r["person"], r["scope"], routing_on=on)
        except Exception:  # noqa: BLE001 - never break maintenance
            log.exception("list routing: targets sync failed")
    if on:
        _resolve_pending(co)


def _resolve_pending(co) -> int:
    from agent_harbor.engine.act import Refused

    db = co.db
    rows = db.query(
        "SELECT * FROM engine_action WHERE type=? AND state='done'"
        " AND json_extract(result, '$.data.write')='pending_setting' ORDER BY action_id LIMIT 20",
        (OP,),
    )
    n = 0
    for a in rows:
        data = _j(a["result"]).get("data") or {}
        pl = _j(a["payload"])
        ch = db.one("SELECT * FROM setting_change WHERE change_id=?", (int(data.get("change_id") or 0),))
        status = ch["status"] if ch is not None else "expired"
        if status == "pending":
            continue
        aid = int(a["action_id"])
        if status == "applied":
            person = str(pl.get("person") or "")
            with db.tx() as c:
                allowed = pl.get("target") in allowed_slugs(c, person, a["scope"])
            try:  # task 0094: writes turned off while the card waited -> dropped, never queued
                _check_write_access(db, person or None, a["scope"])
            except Refused:
                with db.tx() as c:
                    _set_data(c, aid, write="dropped", reason="reminder writes off")
                _say(co, data, f"Not added: {str(pl.get('title') or '')[:80]} ({WRITES_OFF.split(';')[0]}).")
                n += 1
                continue
            if allowed:
                d = _route_and_queue(co, a["scope"], a["caller"], person, pl, data.get("conversation_id"))
                with db.tx() as c:
                    _set_data(c, aid, **d)
                n += 1
                continue
        with db.tx() as c:
            _set_data(c, aid, write="dropped", reason=status)
        _say(co, data, f"Not added: {str(pl.get('title') or '')[:80]} (no permission for {pl.get('list')}).")
        n += 1
    return n
