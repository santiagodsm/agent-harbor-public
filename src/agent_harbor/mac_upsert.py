"""One create path for calendar events and reminders: upsert (task 0132 WP3, NIGHT_HANDOFF_2026-11-15
3.6b; one topic must not become several calendar items).

Every writer goes through `upsert_event` / `upsert_reminder`:
- the engine executor (`Executor._one`: mail, texts, web, travel and school paths),
- list routing's `rem create` (worker/engine_list_routing.py),
- the chat tools `harbor-cal create` / `harbor-reminders create` (the wrappers exec
  `agent_harbor.worker.mac_upsert_cli`, task 0138).

Before creating, the target calendar/list is read (events: the start day -3 .. +4; reminders: the
open ones) and an existing item is looked for, in this order:
1. our own copy: the same harbor URL (a retry) or the same stable key, written as the last notes line
   `harbor-key: <key>` (e.g. `matter/12`, `mail/<Message-ID>`, `school/<record key>`). A key match
   also needs a similar title or the same start, so two appointments from one email stay two.
   Never matched (integration 0138, strict since 0139): an item whose own key differs from the
   write's (both real keys, not `action/` retry ids), even with a word-for-word title (a
   rescheduling email makes a second event; the digest lists the pair for [Merge]), or whose
   title names another thing (`different_items`: a
   name, number, weekday or month on each side that the other lacks: Dec 16 vs Dec 18, Visa vs
   Nova, Nora vs Stefanie).
2. a similar title on the same day (`similar`, strict rules), Harbor's or the owner's;
   for Harbor's own events also an almost identical title within +-3 days (a moved appointment);
   for Harbor's own open reminders a similar title whatever the due date (the Fitly case: one open
   reminder per topic, its due date moved). Both also need `same_topic` (one title's words inside
   the other's, or a shared name plus another shared word).
Found and Harbor's (harbor URL): `update` (time, due, notes) -> state "updated" (or "unchanged").
Found and the owner's (no harbor URL): never touched -> state "linked" (its id is returned so the
matter records it). Nothing found: `create` with the key line in the notes -> "created".

A read that fails is not a licence to create: exit 3/6 stay a failing connector, a timeout is
"could not check" (the executor records outcome_unknown and looks again next time).

Pure besides the helper calls; standard library only; no DB (the worker has none). The matching
helpers (`normalize_tokens`, `similar`) are shared with the coordinator's duplicate scan
(`calendar_dedup`).
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

KEY_PREFIX = "harbor-key: "
# task 0141: the keys of copies merged into this one (auto-merge): a later write from one of their
# sources still finds the kept copy (updated there instead of a new copy)
MERGED_KEY_PREFIX = "harbor-key-merged: "
HARBOR_URL_PREFIX = "harbor://action/"
WINDOW_BACK_DAYS = 3
WINDOW_AHEAD_DAYS = 4  # cal events --to is exclusive of the day's end in practice: one more
STRICT_RATIO = 0.82
MOVED_RATIO = 0.9  # an own event moved by up to 3 days keeps (almost) the same title
JACCARD = 0.6
LOOSE_SHARE = 0.5

# ---- text --------------------------------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+")
STOP = frozenset(
    (
        "a an the and or of for to at in on with from by is are be will de la el los las y en del al "
        "para con por un una o que se su sus hoy today day dia kids ninos children"
    ).split()
)
# multi-word phrases first: they become one token, so "no school" and "sin clases" compare equal
PHRASES = (
    ("no hay clases", "noschool"),
    ("sin clases", "noschool"),
    ("no school", "noschool"),
    ("no classes", "noschool"),
    ("school closed", "noschool"),
    ("day off", "noschool"),
)
# a few Spanish/English words common in duplicates, mapped to one form
SYNONYMS = {
    "cerrado": "closed",
    "cerrada": "closed",
    "fiesta": "party",
    "publicacion": "publish",
    "publishing": "publish",
    "receso": "break",
    "otono": "fall",
    "noviembre": "november",
    "diciembre": "december",
    "octubre": "october",
    "enero": "january",
    "veteranos": "veterans",
    "veterano": "veterans",
    "llamar": "call",
    "llamada": "call",
    "cita": "appointment",
    "pagar": "pay",
    "pago": "pay",
    "payment": "pay",
}


GENERIC = frozenset(
    "revisar review check pay actualizar update call confirmar confirm responder reply enviar send "
    "appointment meeting reunion recordatorio reminder decidir decide pedir ask recibo receipt factura bill "
    "cargo charge".split()
)


def _ascii(text) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()


def normalize_tokens(title) -> list[str]:
    """Significant words of a title: lower case, no accents, dotted acronyms joined ("N.A.S.A." ->
    "nasa"), a few phrases and Spanish words mapped to one form, stop words and 1-letter words out."""
    s = _ascii(title)
    s = re.sub(r"\b(?:[a-z]\.){2,}", lambda m: m.group(0).replace(".", "") + " ", s)
    s = " ".join(_WORD.findall(s))
    for phrase, tok in PHRASES:
        s = re.sub(rf"\b{phrase}\b", tok, s)
    out = []
    for w in s.split():
        w = SYNONYMS.get(w, w)
        if w in STOP or len(w) < 2:
            continue
        out.append(w)
    return out


def similar(a, b, *, loose: bool = False) -> bool:
    """Do two titles name the same thing? Strict (creating, deduping before a write): close text,
    one title's words inside the other's (at least 2 words), or a large share of common words.
    Loose (open reminders of one topic; the duplicate list the owner confirms with [Merge]): also
    2+ common words that are at least half of the shorter title."""
    ta, tb = normalize_tokens(a), normalize_tokens(b)
    if not ta or not tb:
        return False
    if SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() >= STRICT_RATIO:
        return True
    wa, wb = set(ta), set(tb)
    inter = len(wa & wb)
    small = min(len(wa), len(wb))
    if inter >= 2 and (wa <= wb or wb <= wa):
        return True
    if inter / len(wa | wb) >= JACCARD:
        return True
    # loose: the common words must include one that names the thing, not only the action
    # ("revisar", "pay" ... are shared by unrelated reminders: two different bills)
    return loose and inter >= 2 and inter / small >= LOOSE_SHARE and bool((wa & wb) - GENERIC)


def nearly_same(a, b) -> bool:
    ta, tb = " ".join(normalize_tokens(a)), " ".join(normalize_tokens(b))
    return bool(ta) and SequenceMatcher(None, ta, tb).ratio() >= MOVED_RATIO


# ---- different items with similar titles (integration 0138 review blocker) ------------------------
# "No school Dec 16" vs "Dec 18", "Soccer Tue" vs "Thu", "Pagar tarjeta Visa" vs "Nova", "Picnic
# Nora" vs "Stefanie": similar text, different things. A name, number, weekday or month that only
# one title has is a qualifier ("Fitly Plus" vs "Fitly"); one on EACH side means two different items.

_DATE_WORDS = {
    **dict.fromkeys(("mon", "monday", "lun", "lunes"), "monday"),
    **dict.fromkeys(("tue", "tues", "tuesday", "martes"), "tuesday"),
    **dict.fromkeys(("wed", "wednesday", "mie", "miercoles"), "wednesday"),
    **dict.fromkeys(("thu", "thur", "thurs", "thursday", "jue", "jueves"), "thursday"),
    **dict.fromkeys(("fri", "friday", "vie", "viernes"), "friday"),
    **dict.fromkeys(("sat", "saturday", "sab", "sabado"), "saturday"),
    **dict.fromkeys(("sun", "sunday", "dom", "domingo"), "sunday"),
    **dict.fromkeys(("jan", "january", "enero", "ene"), "january"),
    **dict.fromkeys(("feb", "february", "febrero"), "february"),
    **dict.fromkeys(("march", "marzo"), "march"),
    **dict.fromkeys(("apr", "april", "abril", "abr"), "april"),
    **dict.fromkeys(("june", "junio"), "june"),
    **dict.fromkeys(("july", "julio"), "july"),
    **dict.fromkeys(("aug", "august", "agosto", "ago"), "august"),
    **dict.fromkeys(("sep", "sept", "september", "septiembre"), "september"),
    **dict.fromkeys(("oct", "october", "octubre"), "october"),
    **dict.fromkeys(("nov", "november", "noviembre"), "november"),
    **dict.fromkeys(("dec", "december", "diciembre", "dic"), "december"),
}
_DIGITS = re.compile(r"\d+")
# a segment break: a colon, a dash between spaces, brackets, a bar or a slash
_SEGMENTS = re.compile(r"\s*[:|()\[\]/\u2013\u2014]\s*|\s+-\s+")
_CASED_WORD = re.compile(r"[A-Za-z0-9]+")


def _canon(tok: str) -> str:
    """One form for comparing: digits only for a token with a number ("3er"/"3rd" -> "3"), one name
    per weekday and month (EN/ES, short forms)."""
    m = _DIGITS.search(tok)
    if m:
        return m.group(0).lstrip("0") or "0"
    return _DATE_WORDS.get(tok, tok)


def _tokens(title) -> set[str]:
    return {_canon(t) for t in normalize_tokens(title)} | {
        _canon(w) for w in _WORD.findall(_ascii(title)) if _DIGITS.search(w) or w in _DATE_WORDS
    }


def name_tokens(title, other=None) -> set[str]:
    """What names the thing: numbers, weekdays, months, and capitalised words that do not start a
    segment ("Pagar tarjeta Visa" -> visa). A short label before a colon counts whole ("Nora:",
    "Maya and Stefanie:"). Only words that survive normalize_tokens (stop words and phrases are out).
    With `other`: a segment that shares no word with the other title is a description, not a name
    ("Spring Gala - Doors at six" vs "Spring Gala - Example Academy")."""
    raw = unicodedata.normalize("NFKD", str(title or "")).encode("ascii", "ignore").decode()
    own = set(normalize_tokens(title))
    theirs = _tokens(other) if other is not None else None
    out: set[str] = set()
    pos = 0
    for seg in _SEGMENTS.split(raw):
        start = raw.find(seg, pos) if seg else pos
        pos = start + len(seg)
        words = _CASED_WORD.findall(seg)
        label = raw[pos : pos + 2].lstrip().startswith(":") and len(words) <= 3
        shared = label or theirs is None or bool(_tokens(seg) & theirs)
        for i, w in enumerate(words):
            low = w.lower()
            if _DIGITS.search(low) or low in _DATE_WORDS:  # a number, weekday or month: always a name
                out.add(_canon(low))
                continue
            low = SYNONYMS.get(low, low)
            if not shared or low not in own or not w[0].isupper() or (i == 0 and not label):
                continue
            out.add(low)
    return out


def different_items(a, b) -> bool:
    """True when each title has a name the other lacks (two different things however similar)."""
    na, nb = name_tokens(a, b), name_tokens(b, a)
    if not na or not nb:
        return False
    ta, tb = _tokens(a), _tokens(b)
    return bool(na - tb) and bool(nb - ta)


def same_topic(a, b) -> bool:
    """A moved event or one reminder topic: not different items, and one title's words inside the
    other's, or a shared name plus another shared word (Fitly:
    "Renew the Fitly Plus plan" / "Fitly: renew plan")."""
    if different_items(a, b):
        return False
    wa, wb = {_canon(t) for t in normalize_tokens(a)}, {_canon(t) for t in normalize_tokens(b)}
    if wa and wb and (wa <= wb or wb <= wa):
        return True
    names = (name_tokens(a, b) | name_tokens(b, a)) & wa & wb
    return bool(names) and bool((wa & wb) - names)


# ---- task 0141: the same thing across English and Spanish (auto-merge, Family Folder catch-up) ----
# A no-school day / school break is written many ways by the school's EN and ES newsletters and the
# Family Folder ("Fall Break", "Sin clases: receso de otoño", "No school (EXA): ..."). On the same
# day these name one thing; the caller still checks the date, and `different_items` still wins
# (Dec 16 vs Dec 18, Nora vs Stefanie).
_BREAK_WORDS = frozenset(
    "fall winter spring thanksgiving holiday holidays vacaciones vacation festivo feriado".split()
)


def no_school_like(title) -> bool:
    """A title that announces a day (or days) without school: 'no school', 'sin clases', 'no hay
    clases', 'day off', or 'break'/'receso' with a season or holiday word."""
    toks = set(normalize_tokens(title))
    if "noschool" in toks:
        return True
    return "break" in toks and bool(toks & _BREAK_WORDS)


def same_meaning(a, b) -> bool:
    """Do two titles (assumed on the same date) name the same event? Never when each names a
    different thing (`different_items`); yes when the titles are similar (loose) or both announce
    no school / a school break."""
    if different_items(a, b):
        return False
    if similar(a, b, loose=True):
        return True
    return no_school_like(a) and no_school_like(b)


def keys_differ(key, other) -> bool:
    """Both writes carry a stable key and they differ: different source items. A key made from the
    per-write action URL (`action/...`) is only a retry id, so it does not count."""
    if not key or not other or key == other:
        return False
    return not (str(key).startswith("action/") or str(other).startswith("action/"))


def _excluded(key, title, cand: dict) -> bool:
    """A candidate this write must never match: it names another thing, or it comes from another
    source item (another stable key). STRICT (task 0139, orchestrator decision): different real keys
    never match, not even with word-for-word titles. A rescheduling email with its own key (a
    moved interview) therefore makes a second event, and the duplicate scan (`calendar_dedup`)
    lists both in the digest for [Merge]: a visible duplicate is better than a lost event."""
    if different_items(title, cand.get("title")):
        return True
    if key and key in keys_of(cand.get("notes")):
        return False  # task 0141: a copy merged into this one had this key
    return keys_differ(key, key_of(cand.get("notes")))


def key_line(key: str) -> str:
    return f"{KEY_PREFIX}{key}"


def key_of(notes) -> str | None:
    """The stable key stored in an item's notes (last `harbor-key:` line), or None."""
    found = None
    for line in str(notes or "").splitlines():
        line = line.strip()
        if line.startswith(KEY_PREFIX):
            found = line[len(KEY_PREFIX) :].strip() or None
    return found


def keys_of(notes) -> set[str]:
    """Every stable key an item answers to: its own (key_of) and those of copies merged into it."""
    out = set()
    k = key_of(notes)
    if k:
        out.add(k)
    for line in str(notes or "").splitlines():
        line = line.strip()
        if line.startswith(MERGED_KEY_PREFIX):
            v = line[len(MERGED_KEY_PREFIX) :].strip()
            if v:
                out.add(v)
    return out


def with_key(notes, key: str | None) -> str:
    """Notes with the key line last (replacing an older key line)."""
    lines = [ln for ln in str(notes or "").splitlines() if not ln.strip().startswith(KEY_PREFIX)]
    body = "\n".join(lines).rstrip()
    if not key:
        return body
    return f"{body}\n\n{key_line(key)}" if body else key_line(key)


def merged_notes(existing, ours, key: str | None) -> str:
    """Existing notes plus ours when they add something (never drops what is there), key last."""
    old = with_key(existing, None)
    new = with_key(ours, None)
    body = old
    if new and _ascii(new) not in _ascii(old):
        body = f"{old}\n\n{new}" if old else new
    return with_key(body, key)[:4000]


def is_harbor(item: dict) -> bool:
    return str(item.get("url") or "").startswith(HARBOR_URL_PREFIX)


def stable_key(*, source_key=None, matter_id=None, item_key=None, url=None) -> str | None:
    """The stable key of a write: an explicit one, else the matter, else the source item, else the
    action URL's key. Control characters and new lines removed; at most 200 characters."""
    for v, pre in ((source_key, ""), (matter_id, "matter/"), (item_key, "item/")):
        if v not in (None, ""):
            k = f"{pre}{v}"
            break
    else:
        u = str(url or "")
        if not u.startswith(HARBOR_URL_PREFIX):
            return None
        k = "action/" + u[len(HARBOR_URL_PREFIX) :]
    k = re.sub(r"[\x00-\x1f\x7f]+", " ", str(k)).strip()
    return k[:200] or None


# ---- time ----------------------------------------------------------------------------------------


def _dt(value) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10:
            return datetime.fromisoformat(s)
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _day(value) -> str:
    return str(value or "")[:10]


def _same_instant(a, b) -> bool:
    x, y = _dt(a), _dt(b)
    if x is None or y is None:
        return False
    if (x.tzinfo is None) != (y.tzinfo is None):
        return x.replace(tzinfo=None) == y.replace(tzinfo=None)
    return x == y


# ---- result ----------------------------------------------------------------------------------------


@dataclass
class Outcome:
    """state: created | updated | unchanged | linked | failed. `code`/`data`: the helper's last
    answer (exit code and JSON), so callers settle errors as before."""

    state: str
    code: int = 0
    data: dict = field(default_factory=dict)
    external_id: str | None = None
    owner: str = "harbor"  # harbor | owner (whose item it is)
    match: str = ""  # how it was found: url | key | title | moved | topic
    title: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("created", "updated", "unchanged", "linked")

    def message(self, what: str = "calendar") -> str:
        t = self.title or "it"
        return {
            "created": f"Added to the {what}: {t}.",
            "updated": f"Already on your {what} ({t}); updated it instead of adding another.",
            "unchanged": f"Already on your {what} ({t}); nothing to change.",
            "linked": f"Already on your {what} ({t}, yours); left it as it is and did not add another.",
        }.get(self.state, f"Could not write to the {what}: {self.data.get('error') or 'failed'}.")

    def as_json(self) -> dict:
        d = dict(self.data) if isinstance(self.data, dict) else {}
        d["ok"] = self.ok
        d["upsert"] = self.state
        d["owner"] = self.owner
        if self.match:
            d["match"] = self.match
        d["message"] = self.message("calendar" if "event" in d else "reminders")
        return d


def _fail(res) -> Outcome:
    return Outcome("failed", res.code, res.data if isinstance(res.data, dict) else {})


# ---- events --------------------------------------------------------------------------------------


def find_event(events: list[dict], *, title, start, url, key, all_day=False) -> tuple[dict | None, str]:
    """The existing event this write means, and how it matched ('' = none). Pure."""
    day = _day(start)
    own = [e for e in events if isinstance(e, dict)]
    for e in own:
        if url and e.get("url") == url:
            return e, "url"
    if key:
        for e in own:
            if (
                is_harbor(e)
                and key in keys_of(e.get("notes"))
                and (similar(title, e.get("title")) or _same_instant(start, e.get("start")))
            ):
                return e, "key"
    # integration 0138: never a candidate with another stable key, nor one that names another thing
    own = [e for e in own if not _excluded(key, title, e)]
    same_day = [e for e in own if _day(e.get("start")) == day]
    # Harbor's first: an own copy is updated; the owner's is only linked
    for e in sorted(same_day, key=lambda e: not is_harbor(e)):
        if similar(title, e.get("title")):
            return e, "title"
        if (
            not all_day
            and not e.get("all_day")
            and _same_instant(start, e.get("start"))
            and set(normalize_tokens(title)) & set(normalize_tokens(e.get("title")))
        ):
            return e, "title"
    for e in own:
        if (
            is_harbor(e)
            and _day(e.get("start")) != day
            and nearly_same(title, e.get("title"))
            and same_topic(title, e.get("title"))
        ):
            return e, "moved"
    return None, ""


def _window(start) -> tuple[str, str]:
    d = date.fromisoformat(_day(start))
    return (d - timedelta(days=WINDOW_BACK_DAYS)).isoformat(), (
        d + timedelta(days=WINDOW_AHEAD_DAYS)
    ).isoformat()


def upsert_event(helper, params: dict, *, key: str | None = None) -> Outcome:
    """`params`: the `cal create` options (title, start, end, target, url, all-day, notes, location,
    alarms). Reads the target calendar first; creates, updates Harbor's own copy, or links his."""
    title = str(params.get("title") or "")
    start, end = params.get("start"), params.get("end")
    url = params.get("url")
    target = params.get("target") or "default"
    key = key or stable_key(url=url)
    try:
        frm, to = _window(start)
    except ValueError:
        # an unreadable start: the helper's own validation answers the usage error
        return _create(helper, params, key, title)
    res = helper.call("cal", "events", {"from": frm, "to": to, "target": target})
    rows = res.data.get("events") if res.ok and isinstance(res.data, dict) else None
    if not isinstance(rows, list):
        return _fail(res if res.code else type(res)(5, {"ok": False, "error": "could_not_check"}))
    found, how = find_event(
        rows, title=title, start=start, url=url, key=key, all_day=bool(params.get("all-day"))
    )
    if found is None:
        return _create(helper, params, key, title)
    ext = str(found.get("id") or "")
    if not is_harbor(found):
        return Outcome("linked", 0, {"event": found}, ext, "owner", how, str(found.get("title") or title))
    changes: dict = {}
    if start and not _same_instant(start, found.get("start")):
        changes["start"] = start
    if end and not _same_instant(end, found.get("end")):
        changes["end"] = end
    if "all-day" in params and bool(params["all-day"]) != bool(found.get("all_day")):
        changes["all-day"] = bool(params["all-day"])
    if params.get("location") and not found.get("location"):
        changes["location"] = params["location"]
    notes = merged_notes(found.get("notes"), params.get("notes"), key)
    if notes.strip() != str(found.get("notes") or "").strip():
        changes["notes"] = notes
    if not changes:
        return Outcome("unchanged", 0, {"event": found}, ext, "harbor", how, str(found.get("title") or title))
    up = helper.call("cal", "update", {"id": ext, "url": found["url"], **changes})
    if not up.ok:
        return _fail(up)
    ev = up.data.get("event") if isinstance(up.data.get("event"), dict) else found
    return Outcome("updated", 0, {"event": ev}, ext, "harbor", how, str(found.get("title") or title))


def _create(helper, params: dict, key, title) -> Outcome:
    p = dict(params)
    p["notes"] = with_key(p.get("notes"), key)
    res = helper.call("cal", "create", p)
    if not res.ok:
        return _fail(res)
    ev = res.data.get("event") if isinstance(res.data.get("event"), dict) else {}
    return Outcome("created", 0, res.data, str(ev.get("id") or "") or None, "harbor", "", title)


# ---- reminders -----------------------------------------------------------------------------------


def find_reminder(rows: list[dict], *, title, due, url, key) -> tuple[dict | None, str]:
    """The open reminder this write means, and how it matched ('' = none). Pure."""
    open_ = [r for r in rows if isinstance(r, dict) and not r.get("completed")]
    for r in open_:
        if url and r.get("url") == url:
            return r, "url"
    if key:
        for r in open_:
            if is_harbor(r) and key in keys_of(r.get("notes")) and similar(title, r.get("title"), loose=True):
                return r, "key"
    # integration 0138: never a candidate with another stable key, nor one that names another thing
    open_ = [r for r in open_ if not _excluded(key, title, r)]
    day = _day(due)
    for r in sorted(open_, key=lambda r: not is_harbor(r)):
        if _day(r.get("due")) == day and similar(title, r.get("title")):
            return r, "title"
    for r in open_:
        if is_harbor(r) and similar(title, r.get("title"), loose=True) and same_topic(title, r.get("title")):
            return r, "topic"
    return None, ""


def upsert_reminder(helper, params: dict, *, key: str | None = None) -> Outcome:
    """`params`: the `rem create` options (title, url, target, due, notes, priority)."""
    title = str(params.get("title") or "")
    url = params.get("url")
    key = key or stable_key(url=url)
    res = helper.call("rem", "list", {"target": params.get("target") or "default"})
    rows = res.data.get("reminders") if res.ok and isinstance(res.data, dict) else None
    if not isinstance(rows, list):
        return _fail(res if res.code else type(res)(5, {"ok": False, "error": "could_not_check"}))
    found, how = find_reminder(rows, title=title, due=params.get("due"), url=url, key=key)
    if found is None:
        p = dict(params)
        p["notes"] = with_key(p.get("notes"), key)
        cr = helper.call("rem", "create", p)
        if not cr.ok:
            return _fail(cr)
        r = cr.data.get("reminder") if isinstance(cr.data.get("reminder"), dict) else {}
        return Outcome("created", 0, cr.data, str(r.get("id") or "") or None, "harbor", "", title)
    ext = str(found.get("id") or "")
    if not is_harbor(found):
        return Outcome(
            "linked", 0, {"reminder": found}, ext, "owner", how, str(found.get("title") or title)
        )
    changes: dict = {}
    due = params.get("due")
    if due and not (
        _same_instant(due, found.get("due")) or (len(str(due)) == 10 and _day(found.get("due")) == due)
    ):
        changes["due"] = due
    notes = merged_notes(found.get("notes"), params.get("notes"), key)
    if notes.strip() != str(found.get("notes") or "").strip():
        changes["notes"] = notes
    if not changes:
        return Outcome(
            "unchanged", 0, {"reminder": found}, ext, "harbor", how, str(found.get("title") or title)
        )
    up = helper.call("rem", "update", {"id": ext, **changes})
    if not up.ok:
        return _fail(up)
    r = up.data.get("reminder") if isinstance(up.data.get("reminder"), dict) else found
    return Outcome("updated", 0, {"reminder": r}, ext, "harbor", how, str(found.get("title") or title))


# ---- the chat tools' `create` (harbor-cal / harbor-reminders exec this) ----------------------------

FLAGS = {"all-day", "include-completed"}
INT_OPTS = {"priority"}
LIST_OPTS = {"alarms"}


def parse_argv(argv: list[str]) -> dict:
    """`--title T --start D ... [--all-day] [--alarms 10,60] [--key K]` or `--input -` (JSON on
    stdin), the same shapes harbor-mac takes. Raises ValueError on a malformed line."""
    params: dict = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if not a.startswith("--") or len(a) < 3:
            raise ValueError(f"unexpected argument {a!r}")
        name = a[2:]
        if name in FLAGS:
            params[name] = True
            i += 1
            continue
        if i + 1 >= len(argv):
            raise ValueError(f"--{name} needs a value")
        v = argv[i + 1]
        if name == "input":
            data = json.loads(sys.stdin.read() if v == "-" else Path(v).read_text())
            if not isinstance(data, dict):
                raise ValueError("--input must be a JSON object")
            params.update(data)
        elif name in INT_OPTS:
            params[name] = int(v)
        elif name in LIST_OPTS:
            params[name] = [x for x in v.split(",") if x]
        else:
            params[name] = v
        i += 2
    return params
