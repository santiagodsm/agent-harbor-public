"""Family Folder bridge, plain text side (task 0140 WP9; NIGHT_HANDOFF_2026-11-15 section 3b).

Pure code, no model, no process, no network: shared by the coordinator (diff, attribution) and the
worker (review-first dedupe and the writer). Everything here works on the exact bytes of the five
Markdown files (decoded as UTF-8), so a write changes only what it inserts or moves.

- `parse_rules(readme)` reads README.md's rules (who writes which file, dated entries, newest at the
  top, keep words, the size alert, the archive line). Nothing is hardcoded that the README states:
  a README that no longer states a rule the writer depends on makes `Rules.ok` False and the bridge
  stops writing (fail closed) until someone looks.
- `parse(text)` splits a file into sections (headings and bold pseudo-headings such as
  `**Needs / action items:**`) and entries: dated headings (`## 2026-11-13 — ...`), dated bullets
  (`- 2026-11-13: ...`, `- **Archived 2026-11-01** — ...`) and undated bullets/paragraphs.
- `entry_key` identifies an entry by its normalised text, so the diff of two snapshots is the set of
  keys that are new (wording changes of an old entry show as a new entry, never as a lost one).
- `facts(text, ...)` pulls (date, child, keywords) facts out of plain text; `review` compares the
  facts of a proposed entry with every entry of all five files (any writer: the old Muse,
  Andrea's side, Harbor) and keeps only what is new, or turns a moved date into a correction.
- `insert_*` add one entry at the top of a section; `remove_entries` takes entries out for the
  monthly archive; `preserved(old, new, ...)` proves that every byte of the old file is still
  there in order (only our insertion is new), which the writer checks before any upload.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta

FILES = ("README.md", "owner-notes.md", "andrea-notes.md", "family-shared.md", "ARCHIVE.md")
OURS = "owner-notes.md"
THEIRS = "andrea-notes.md"
SHARED = "family-shared.md"
ARCHIVE = "ARCHIVE.md"
README = "README.md"

DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_BOLD_LABEL = re.compile(r"^\*\*([^*]{1,80}?):?\*\*\s*$")
_BULLET = re.compile(r"^- ")
_RULE = re.compile(r"^-{3,}\s*$")
_DATED_BULLET = re.compile(r"^- (?:\*\*[A-Za-z ]*)?(20\d\d-\d\d-\d\d)")
_DATED_HEAD = re.compile(r"^(20\d\d-\d\d-\d\d)\b")

MONTHS = {
    m: i + 1
    for i, ms in enumerate(
        (
            ("jan", "january", "ene", "enero"),
            ("feb", "february", "febrero"),
            ("mar", "march", "marzo"),
            ("apr", "april", "abr", "abril"),
            ("may", "mayo"),
            ("jun", "june", "junio"),
            ("jul", "july", "julio"),
            ("aug", "august", "ago", "agosto"),
            ("sep", "sept", "september", "septiembre"),
            ("oct", "october", "octubre"),
            ("nov", "november", "noviembre"),
            ("dec", "december", "dic", "diciembre"),
        )
    )
    for m in ms
}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
# "Nov 20", "Fri Nov 6", "November 20, 2026", "Nov 23-27", "Dec 21-Jan 1", "Dec 21, 2026-Fri Jan 1, 2027"
_MD_RE = re.compile(
    rf"\b({_MON})\.?\s+(\d{{1,2}})(?:,\s*(20\d\d))?"
    rf"(?:\s*[-–]\s*(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+)?(?:({_MON})\.?\s+)?(\d{{1,2}})(?:,\s*(20\d\d))?)?",
    re.I,
)

STOP = frozenset(
    """the and for with from this that these those have has had will would should could into onto
    about after before their there they them then than what when where which while your yours ours
    please know andy andrea andrea's owner owner's muse muse's let also just only still
    already more most some any each every both other next last week weeks today tonight tomorrow
    item items school grade newsletter reminder reminders shared family list calendar added adding
    need needs does done note notes entry entries logged details full here page link links via
    monday tuesday wednesday thursday friday saturday sunday mon tue wed thu fri sat sun
    january february march april june july august september october november december
    jan feb mar apr jun jul aug sep sept oct nov dec nothing action actions new pending queued
    iphone offline online could not run this time times date dates""".split()
)

KEEP_DEFAULT: tuple[str, ...] = ()


# ---- README rules ----------------------------------------------------------------------------------


@dataclass
class Rules:
    ok: bool
    problems: list[str]
    writers: dict[str, str]  # file -> who writes (README's table, verbatim)
    our_files: tuple[str, ...]  # files our assistant may write
    their_files: tuple[str, ...]  # files only the other assistant writes
    newest_at_top: bool
    date_format: str
    keep_words: tuple[str, ...]
    max_shared_lines: int | None
    archive_file: str | None
    our_role: str  # the README's name for our assistant ("Owner's Muse")
    family: dict[str, str] = field(default_factory=dict)  # name -> role line


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def parse_rules(readme: str) -> Rules:
    """The rules the bridge depends on, read from README.md. `ok` is False when one of them can no
    longer be found (the bridge then writes nothing)."""
    problems: list[str] = []
    writers: dict[str, str] = {}
    for line in readme.splitlines():
        m = re.match(r"^\|\s*`([^`]+\.md)`[^|]*\|\s*([^|]+?)\s*\|", line)
        if m:
            writers[m.group(1)] = m.group(2)
    roles = re.findall(r"\*\*([^*]+?Muse)\*\*\s*[—-]\s*assistant to ([A-Z][a-z]+)", readme)
    our_role = next((r for r, who in roles if who.lower().startswith("owner")), "")
    their_role = next((r for r, who in roles if who.lower().startswith("andrea")), "")
    if not our_role or not their_role:
        problems.append("the two assistants' roles are not named in README")
    ours: list[str] = []
    theirs: list[str] = []
    for f, who in writers.items():
        w = who.lower()
        if f == README:
            continue  # edited only when Owner asks: never by this bridge
        if "either" in w or (our_role and our_role.lower() in w):
            ours.append(f)
        elif their_role and their_role.lower() in w:
            theirs.append(f)
    if OURS not in ours:
        problems.append(f"README no longer says we write {OURS}")
    if THEIRS not in theirs:
        problems.append(f"README no longer says {THEIRS} is the other side's")
    newest = bool(
        re.search(r"at\s+the\s+\*{0,2}top\*{0,2}\s+of\s+the\s+(?:relevant\s+)?section", readme, re.I)
    )
    if not newest:
        problems.append("README no longer says new entries go at the top of the section")
    fmt = "YYYY-MM-DD" if re.search(r"`?YYYY-MM-DD`?", readme) else ""
    if not fmt:
        problems.append("README no longer states the YYYY-MM-DD date format")
    keep = tuple(
        dict.fromkeys(
            w.lower()
            for w in re.findall(r'"([A-Za-zÁÉÍÓÚáéíóúñ]+)"', readme)
            if w.lower() in ("keep", "guardar", "conservar", "no podar")
        )
    )
    m = re.search(r"pasa de ~?(\d+) l[ií]neas|over ~?(\d+) lines", readme, re.I)
    max_lines = int(next(g for g in m.groups() if g)) if m else None
    archive = ARCHIVE if ARCHIVE in writers else None
    if archive is None:
        problems.append("README no longer lists ARCHIVE.md")
    family: dict[str, str] = {}
    for m2 in re.finditer(r"^\s*-\s+([A-ZÁÉÍÓÚ][a-záéíóúñ]+)\s+[—-]\s+(.+)$", readme, re.M):
        family[m2.group(1)] = m2.group(2).strip()
    return Rules(
        ok=not problems,
        problems=problems,
        writers=writers,
        our_files=tuple(ours),
        their_files=tuple(theirs),
        newest_at_top=newest,
        date_format=fmt,
        keep_words=keep or KEEP_DEFAULT,
        max_shared_lines=max_lines,
        archive_file=archive,
        our_role=our_role,
        family=family,
    )


def children(rules: Rules) -> dict[str, str]:
    """Child name keys from the README's family list ('stefanie' for Stephanie/Stefanie): key -> name."""
    out = {}
    for name, role in rules.family.items():
        if re.search(r"daughter|son\b|hija|hijo", role, re.I):
            out[child_key(name)] = name
    return out


def child_key(name: str) -> str:
    """'Stephanie' and 'Stefanie' are the same child (the README spells it one way, the files the other)."""
    n = _norm(name).replace("ph", "f")
    return re.sub(r"[^a-z]", "", n)


# ---- parsing -----------------------------------------------------------------------------------------


@dataclass
class Entry:
    file: str
    path: tuple[str, ...]  # section headings (and bold labels) above it, outermost first
    start: int  # line index (inclusive)
    end: int  # line index (exclusive)
    text: str  # the entry's lines joined
    date: str | None  # its own YYYY-MM-DD, if dated
    kind: str  # 'heading' | 'bullet' | 'para'

    @property
    def key(self) -> str:
        return entry_key(self.file, self.text)


@dataclass
class Section:
    path: tuple[str, ...]
    level: int  # 1-6 heading level; 7 for a bold label
    start: int  # the heading line
    body: int  # first line after the heading
    end: int  # exclusive


@dataclass
class Doc:
    file: str
    lines: list[str]  # with their line endings
    sections: list[Section]
    entries: list[Entry]


def entry_key(file: str, text: str) -> str:
    body = " ".join(text.split())
    return hashlib.sha256(f"{file}\n{body}".encode()).hexdigest()


def _clean_heading(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("*", "")).strip()


def parse(file: str, text: str) -> Doc:
    lines = text.splitlines(keepends=True)
    sections: list[Section] = []
    stack: list[tuple[int, str, int]] = []  # (level, title, section index)
    entries: list[Entry] = []

    def path() -> tuple[str, ...]:
        return tuple(t for _, t, _ in stack)

    def close(level: int, at: int) -> None:
        while stack and stack[-1][0] >= level:
            sections[stack.pop()[2]].end = at

    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i].rstrip("\r\n")
        h = _HEADING.match(raw)
        b = _BOLD_LABEL.match(raw)
        if h:
            level = len(h.group(1))
            title = _clean_heading(h.group(2))
            dm = _DATED_HEAD.match(title)
            if dm and stack:
                # a dated heading is an entry (owner-notes / andrea-notes style), not a section
                j = i + 1
                while j < n:
                    r = lines[j].rstrip("\r\n")
                    hm = _HEADING.match(r)
                    if _RULE.match(r) or (hm and len(hm.group(1)) <= level):
                        break
                    j += 1
                k = j
                while k > i + 1 and not lines[k - 1].strip():
                    k -= 1
                entries.append(Entry(file, path(), i, k, "".join(lines[i:k]), dm.group(1), "heading"))
                i = j
                continue
            close(level, i)
            sections.append(Section(path() + (title,), level, i, i + 1, n))
            stack.append((level, title, len(sections) - 1))
            i += 1
            continue
        if b and stack:
            close(7, i)
            title = _clean_heading(b.group(1))
            sections.append(Section(path() + (title,), 7, i, i + 1, n))
            stack.append((7, title, len(sections) - 1))
            i += 1
            continue
        if _RULE.match(raw):
            if stack and stack[-1][0] == 7:
                close(7, i)
            i += 1
            continue
        if _BULLET.match(raw):
            j = i + 1
            while j < n:
                r = lines[j].rstrip("\r\n")
                if (
                    not r.strip()
                    or _BULLET.match(r)
                    or _HEADING.match(r)
                    or _BOLD_LABEL.match(r)
                    or _RULE.match(r)
                ):
                    break
                if not r.startswith((" ", "\t")):
                    break
                j += 1
            dm = _DATED_BULLET.match(raw)
            entries.append(
                Entry(file, path(), i, j, "".join(lines[i:j]), dm.group(1) if dm else None, "bullet")
            )
            i = j
            continue
        if raw.strip() and stack and stack[-1][0] >= 2:
            j = i + 1
            while j < n:
                r = lines[j].rstrip("\r\n")
                if (
                    not r.strip()
                    or _BULLET.match(r)
                    or _HEADING.match(r)
                    or _BOLD_LABEL.match(r)
                    or _RULE.match(r)
                ):
                    break
                j += 1
            entries.append(Entry(file, path(), i, j, "".join(lines[i:j]), None, "para"))
            i = j
            continue
        i += 1
    close(0, n)
    return Doc(file, lines, sections, entries)


def find_section(doc: Doc, want: tuple[str, ...] | list[str]) -> Section | None:
    """The section whose path matches `want` part by part (each part a case-insensitive prefix or
    substring of the heading; 'Stephanie' matches 'Stefanie'). The deepest exact-length match wins."""
    want_n = [child_key(w) for w in want]
    best = None
    for s in doc.sections:
        if len(s.path) < len(want_n):
            continue
        # match the wanted parts in order against the path's tail-anchored subsequence
        it = iter(child_key(p) for p in s.path)
        if all(any(w in p for p in it) for w in want_n) and child_key(s.path[-1]).find(want_n[-1]) >= 0:
            if best is None or len(s.path) < len(best.path):
                best = s
    return best


# ---- facts -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fact:
    day: date
    child: str  # child key or '*'
    words: frozenset[str]


def _year_for(month: int, day_n: int, ref: date) -> date | None:
    for y in (ref.year, ref.year + 1, ref.year - 1):
        try:
            d = date(y, month, day_n)
        except ValueError:
            return None
        if ref - timedelta(days=120) <= d <= ref + timedelta(days=300):
            return d
    return None


def dates_in(text: str, ref: date) -> list[date]:
    """Every calendar day the text names (ranges expanded, at most 40 days per range). The year of a
    'Nov 20' is the one nearest after `ref` (the entry's own date), like a person would read it."""
    out: list[date] = []
    for m in DATE_RE.finditer(text):
        try:
            out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in _MD_RE.finditer(text):
        mon = MONTHS[m.group(1).lower()]
        d1 = (
            date(int(m.group(3)), mon, int(m.group(2)))
            if m.group(3) and _valid(int(m.group(3)), mon, int(m.group(2)))
            else _year_for(mon, int(m.group(2)), ref)
        )
        if d1 is None:
            continue
        out.append(d1)
        if m.group(5):
            mon2 = MONTHS[m.group(4).lower()] if m.group(4) else mon
            y2 = int(m.group(6)) if m.group(6) else (d1.year + (1 if mon2 < mon else 0))
            if _valid(y2, mon2, int(m.group(5))):
                d2 = date(y2, mon2, int(m.group(5)))
                k = d1 + timedelta(days=1)
                while k <= d2 and (k - d1).days <= 40:
                    out.append(k)
                    k += timedelta(days=1)
    return sorted(set(out))


def _valid(y: int, m: int, d: int) -> bool:
    try:
        date(y, m, d)
        return True
    except ValueError:
        return False


def words(text: str, kids: dict[str, str]) -> frozenset[str]:
    t = _norm(DATE_RE.sub(" ", text))
    out = set()
    for w in re.findall(r"[a-z][a-z'\-]{3,}", t):
        w = w.strip("'-")
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) < 4 or w in STOP or child_key(w) in kids:
            continue
        out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)
    return frozenset(out)


def kids_in(text: str, kids: dict[str, str]) -> set[str]:
    found = set()
    for w in re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñ]+", text):
        k = child_key(w)
        if k in kids:
            found.add(k)
    return found


def facts(text: str, ref: date, kids: dict[str, str]) -> list[Fact]:
    """Facts of one line or short entry: each named day x each named child ('*' when none)."""
    ws = words(text, kids)
    who = kids_in(text, kids) or {"*"}
    return [Fact(d, c, ws) for d in dates_in(text, ref) for c in who]


def _overlap(a: frozenset[str], b: frozenset[str]) -> int:
    return len(a & b)


def same_event(a: Fact, b: Fact, *, strong: bool = False) -> bool:
    if a.child != "*" and b.child != "*" and a.child != b.child:
        return False
    k = _overlap(a.words, b.words)
    small = min(len(a.words), len(b.words)) or 1
    need = 3 if strong else 2
    return k >= min(need, small) and k / small >= (0.5 if strong else 0.34)


@dataclass
class Proposed:
    """One fact line we want the folder to say, with the date it is about."""

    text: str  # plain language, one line, no tool talk
    day: str | None = None  # YYYY-MM-DD the fact is about (else read from the text)
    child: str | None = None  # child key, if about one child
    exact: bool = False  # an answer or a statement, not an event: covered only by the same words


@dataclass
class Verdict:
    keep: list[Proposed]  # new facts: write them
    corrections: list[tuple[Proposed, str]]  # (fact, old date as written) : write one correction
    covered: list[Proposed]  # already said by someone: write nothing


def corpus(docs: dict[str, Doc], kids: dict[str, str]) -> list[tuple[Entry, list[Fact]]]:
    out = []
    for d in docs.values():
        if d.file == README:
            continue
        for e in d.entries:
            ref = date.fromisoformat(e.date) if e.date else None
            if ref is None:
                m = DATE_RE.search(e.text)
                ref = date.fromisoformat(m.group(0)) if m else date.today()
            # long entries (a weekly note) are split per sentence so each fact keeps its own words
            for part in re.split(r"(?<=[.;])\s+|\n", e.text):
                fs = facts(part, ref, kids)
                if fs:
                    out.append((e, fs))
    return out


def review(proposed: list[Proposed], docs: dict[str, Doc], kids: dict[str, str], today: date) -> Verdict:
    """Review first (Owner's rule, 2026-11-15): compare FACTS (event + date + child), not wording,
    with everything any writer already put in the five files."""
    seen = corpus(docs, kids)
    v = Verdict([], [], [])
    for p in proposed:
        ref = date.fromisoformat(p.day) if p.day else today
        mine = [] if p.exact else facts(p.text, ref, kids)
        if p.day and not p.exact:
            d = date.fromisoformat(p.day)
            mine = (
                [f for f in mine if f.day == d]
                or [Fact(d, f.child, f.words) for f in mine[:1]]
                or [Fact(d, p.child or "*", words(p.text, kids))]
            )
        if p.child:
            mine = [Fact(f.day, p.child, f.words) for f in mine]
        if not mine:
            # nothing datable: covered only when an entry says the same thing word for word
            norm = " ".join(_norm(p.text).split())
            if any(norm in " ".join(_norm(e.text).split()) for e, _ in seen):
                v.covered.append(p)
            else:
                v.keep.append(p)
            continue
        covered = all(any(f.day == g.day and same_event(f, g) for _, fs in seen for g in fs) for f in mine)
        if covered:
            v.covered.append(p)
            continue
        # same event (strong match) said with other days only: the date moved
        moved = None
        for f in mine:
            olds = [g for _, fs in seen for g in fs if same_event(f, g, strong=True)]
            if olds and not any(g.day == f.day for g in olds):
                moved = max(olds, key=lambda g: g.day)
        if moved is not None:
            v.corrections.append((p, f"{moved.day:%a %b} {moved.day.day}"))
        else:
            v.keep.append(p)
    return v


# ---- writing -----------------------------------------------------------------------------------------


def _eol(doc: Doc) -> str:
    for ln in doc.lines:
        if ln.endswith("\r\n"):
            return "\r\n"
    return "\n"


def one_line(s: str, n: int = 900) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def insert_heading_entry(doc: Doc, day: str, title: str, body: str) -> str:
    """owner-notes.md style: `## <day> — <title>`, a blank line, the body, then `---`, at the top
    of the dated entries (after the file's header block). Returns the new text."""
    nl = _eol(doc)
    first = next((e for e in doc.entries if e.kind == "heading"), None)
    block = f"## {day} — {one_line(title, 160)}{nl}{nl}{body.strip()}{nl}{nl}---{nl}{nl}"
    if first is None:
        # no dated entry yet: after the first `---` rule, else at the end
        at = next((i + 1 for i, ln in enumerate(doc.lines) if _RULE.match(ln.rstrip("\r\n"))), len(doc.lines))
        pre = "".join(doc.lines[:at])
        if pre and not pre.endswith(nl + nl):
            pre += nl
        return pre + block + "".join(doc.lines[at:])
    return "".join(doc.lines[: first.start]) + block + "".join(doc.lines[first.start :])


def insert_bullet(doc: Doc, path: tuple[str, ...] | list[str], line: str) -> str | None:
    """`- <line>` at the top of the section's list (before its first entry; right under the heading
    when it has none). None when the section does not exist (the caller decides; never guessed)."""
    sec = find_section(doc, path)
    if sec is None:
        return None
    nl = _eol(doc)
    inside = [e for e in doc.entries if sec.body <= e.start < sec.end and e.path[: len(sec.path)] == sec.path]
    # entries of a deeper subsection do not count as this section's top
    own = [e for e in inside if e.path == sec.path]
    text = f"- {one_line(line)}{nl}"
    if own:
        at = own[0].start
    else:
        at = sec.body
        while at < sec.end and not doc.lines[at].strip():
            at += 1
        if at > sec.body and at < len(doc.lines):
            pass
        # keep one blank line after a real heading when the original had one
    return "".join(doc.lines[:at]) + text + "".join(doc.lines[at:])


def remove_entries(doc: Doc, keys: set[str]) -> str:
    """The file without the entries whose key is in `keys` (the archive move). A heading entry also
    loses its `---` separator and the blank lines after it, so the layout stays the same."""
    drop: set[int] = set()
    for e in doc.entries:
        if e.key not in keys:
            continue
        end = e.end
        if e.kind == "heading":
            while end < len(doc.lines) and not doc.lines[end].strip():
                end += 1
            if end < len(doc.lines) and _RULE.match(doc.lines[end].rstrip("\r\n")):
                end += 1
            while end < len(doc.lines) and not doc.lines[end].strip():
                end += 1
        drop.update(range(e.start, end))
    return "".join(ln for i, ln in enumerate(doc.lines) if i not in drop)


def preserved(old: str, new: str) -> bool:
    """Every line of `old` is still in `new`, in the same order and byte for byte (only lines were
    added). The writer refuses any upload that fails this for a file it only appends to."""
    it = iter(new.splitlines(keepends=True))
    return all(any(ln == m for m in it) for ln in old.splitlines(keepends=True))


def kept_except(old: str, new: str, removed_keys: set[str], file: str) -> bool:
    """For a prune: `new` equals `old` minus exactly the removed entries (nothing else changed)."""
    return remove_entries(parse(file, old), removed_keys) == new


def lines_count(text: str) -> int:
    return len(text.splitlines())


# ---- monthly prune (README "Limpieza y mantenimiento") ------------------------------------------------


@dataclass
class PrunePick:
    entry: Entry
    why: str


def prune_plan(
    docs: dict[str, Doc], rules: Rules, today: date, *, andrea_keys: set[str]
) -> list[PrunePick]:
    """What the monthly clean-up would move to ARCHIVE. Conservative on purpose (README: 'si dudas,
    déjalo'): only dated entries older than 30 days whose every named day is past, never undated
    lines, never the other side's file or an entry attributed to her, never an entry with a keep
    word, never identity/rules text."""
    kids = children(rules)
    picks: list[PrunePick] = []
    for f in (OURS, SHARED):
        d = docs.get(f)
        if d is None or f in rules.their_files:
            continue
        for e in d.entries:
            if e.date is None or e.key in andrea_keys:
                continue
            low = _norm(e.text)
            if any(k in low for k in rules.keep_words) or "from andrea" in low:
                continue
            ed = date.fromisoformat(e.date)
            if (today - ed).days < 30:
                continue
            ds = [x for x in dates_in(e.text, ed) if x != ed]
            if not ds or max(ds) >= today:
                continue
            if any(_norm(p).startswith(("trip plans",)) for p in e.path) and max(ds) >= today:
                continue
            what = one_line(re.sub(r"^#+\s*|^-\s*", "", e.text.splitlines()[0]), 140)
            picks.append(PrunePick(e, f"all its dates passed (last {max(ds):%b} {max(ds).day}); {what}"))
    del kids
    return picks


def archive_lines(picks: list[PrunePick], today: date) -> list[str]:
    """README format: `- **Archived YYYY-MM-DD** — <file> — <why>`; the moved text follows as an
    indented quote so nothing is lost (move, never delete)."""
    out = []
    for p in picks:
        quoted = " / ".join(one_line(x, 400) for x in p.entry.text.splitlines() if x.strip())
        out.append(f"**Archived {today.isoformat()}** — {p.entry.file} — {p.why}. Moved text: {quoted}")
    return out
