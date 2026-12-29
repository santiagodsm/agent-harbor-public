"""School brief, pure parts (task 0112 S1; handoff 2026-10-29 section 5 item 5 S1; family doc v0.7
"Weekly school brief" and "EXA sources and child grade progression").

No network, no process, no database: the worker (school_worker.py) fetches, the coordinator
(school.py) stores. Everything here is plain functions over text, links and dates, so the v0.7
acceptance scenarios run on fixtures.

- Dates: `dates_in(text)` finds dates in a listing label, a file name or a PDF's own text
  (US M/D/Y, ISO, "October 23, 2026", "23 de octubre de 2026"). `school_year_of(d)` maps a date to
  the academic year it belongs to (August starts a year). `years_in(text)` finds "2026-2027" /
  "2026-27" in a PDF.
- Discovery: `candidates(page_url, links, archive_prefixes)` lists the newsletter candidates of
  an official page (PDF links, plus document links under the archive's own path). Each carries
  its evidence (listing position, label date, file name date). Position is EVIDENCE ONLY: it
  never decides which issue is newest (v0.7: "never assume the first link is newest").
- Choice: `choose_latest(issues, academic_year)` picks the newest APPLICABLE issue by its best
  date (the PDF's own issue date first, then the listing date, then the file name date), keeping
  only the active academic year. No date at all: not chosen (a status notice says why). Task 0123:
  only a current issue counts: this week's, else the newest whose week starts from 14 days back to
  7 days ahead (a future date only from the listing, the file name or a PDF week range); none in
  that window: none is chosen and the notice says there is no current one.
- Grade progression: `grade_links(links, grade, host)` finds official navigation links that name a
  grade ("3rd Grade", "Second grade", "Grade 3"). The URL is the href exactly as the school
  published it; this module never builds a URL by editing digits (`never_digit_edit` is the
  check the tests use). `progression(...)` decides: keep, summer (no change), or activate the
  upcoming grade ONLY with verified evidence (an official link to that grade's page plus an issue
  from that page whose own school year is the new year, dated inside it and not in the future).
- Structure: `structure(page)` is a coarse fingerprint (has PDF links, has an archive link, names
  the grade). A change of it pauses the job for review (v0.7 "page changes ... pause the job").
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from agent_harbor.personal import SETTINGS

MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
    # Spanish (a bilingual school may publish both)
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
_ISO_RE = re.compile(r"(?<!\d)(20\d\d)[-_./](\d{1,2})[-_./](\d{1,2})(?!\d)")
# Task 0122: one separator inside one date ("10/26/26", "10-26-2026"), so a week range such as
# "10/26-10/30" is never read as 10/26/2010.
_US_RE = re.compile(r"(?<!\d)(\d{1,2})([-_./])(\d{1,2})\2(\d{4}|\d{2})(?!\d)")
# A "M/D-M/D" week range ("10/26-10/30", "9.28-10.1", "10/26-10/30/2026"): its
# start day, never M/D/YY. Review r3 minor 6: with or without a year on the end, the start day.
_RANGE_RE = re.compile(
    r"(?<![\d./])(\d{1,2})([./])(\d{1,2})\s*[-–—]+\s*(\d{1,2})\2(\d{1,2})(?:\2(\d{4}|\d{2}))?(?!\d)(?![./-]\d)"
)
_EN_RE = re.compile(rf"\b({_MON})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d\d)\b", re.I)
_EN_DM_RE = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MON})\.?,?\s+(20\d\d)\b", re.I)
_ES_RE = re.compile(rf"\b(\d{{1,2}})\s+de\s+({_MON})(?:\s+de)?\s+(20\d\d)\b", re.I)
# "October 26-30", "Oct 26 - Nov 1, 2026": the start day (review r3 minor 6, the named form)
_EN_RANGE_RE = re.compile(
    rf"\b({_MON})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*[-–—]+\s*(?:({_MON})\.?\s+)?(\d{{1,2}})"
    rf"(?:st|nd|rd|th)?(?!\d)(?:,?\s+(20\d\d)\b)?",
    re.I,
)
_YEAR_RE = re.compile(r"(?<!\d)(20\d\d)\s*[-/–—]\s*(20\d\d|\d\d)(?!\d)")
YEAR_START_MONTH = 8  # an academic year runs August to July; the school's own term ends in May
SUMMER_MONTHS = (6, 7)  # after the May term ends, before the new year starts
# Task 0123: which issue is current. An issue whose week starts up to AHEAD_DAYS after today
# (posted early) is accepted; one whose week started more than STALE_DAYS ago never is.
AHEAD_DAYS = 7
STALE_DAYS = 14
CURRENT_WEEK_DAYS = 6  # this week: a week start from today - 6 to today

ORDINALS = {
    1: ("1st", "first"),
    2: ("2nd", "second"),
    3: ("3rd", "third"),
    4: ("4th", "fourth"),
    5: ("5th", "fifth"),
    6: ("6th", "sixth"),
    7: ("7th", "seventh"),
    8: ("8th", "eighth"),
}


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year_start(academic_year: str | None) -> int:
    """First calendar year of `academic_year` ("2026-2027" -> 2026); today's when none is given."""
    try:
        return int(str(academic_year).split("-", 1)[0]) if academic_year else _today_start()
    except ValueError:
        return _today_start()


def _today_start() -> int:
    return int(school_year_of(date.today()).split("-", 1)[0])


def in_year_date(start: int, mon: int, day: int) -> date | None:
    """Month/day placed inside the academic year that starts in `start` (August-December = start)."""
    if not 1 <= mon <= 12:
        return None
    return _safe_date(start if mon >= YEAR_START_MONTH else start + 1, mon, day)


def _mask(s: str, m) -> str:
    return s[: m.start()] + " " * (m.end() - m.start()) + s[m.end() :]


def _range_start(start: int, mon: int, day: int, end_mon: int, year: int | None) -> tuple[date | None, bool]:
    """A range's start day: in the written year (the end's year; a range across New Year starts the
    year before), else placed in the academic year starting in `start`. (date, year written)."""
    if year is not None:
        return _safe_date(year if mon <= end_mon else year - 1, mon, day), True
    return in_year_date(start, mon, day), False


def scan_dates(text: str, academic_year: str | None = None) -> list[tuple[date, bool]]:
    """Every date in a text, in order of appearance (duplicates kept once), each with `written`:
    True only when a 4-digit year is written for it. Year-less ranges and 2-digit years are
    inferred (`written` False): review r3, an inferred year never proves a school year.

    Task 0122 (r2 deploy): a week range gives its first day, placed in the academic year
    (`academic_year`, else today's); it is never read as M/D/YY. A date with a 2-digit year that
    falls outside the academic year (or the one next to it) is stray digits and dropped, so it can
    never override a better date."""
    s = unquote(str(text or ""))
    start = _year_start(academic_year)
    found: list[tuple[int, date, bool]] = []
    masked = s
    for m in _RANGE_RE.finditer(s):
        raw = m.group(6)
        year = int(raw) if raw and len(raw) == 4 else None
        d, w = _range_start(start, int(m.group(1)), int(m.group(3)), int(m.group(4)), year)
        if d:
            found.append((m.start(), d, w))
        # the range is consumed either way: its pieces are not dates of their own
        masked = _mask(masked, m)
    for m in _EN_RANGE_RE.finditer(masked):
        mon = MONTHS[m.group(1).lower()]
        end_mon = MONTHS[m.group(3).lower()] if m.group(3) else mon
        year = int(m.group(5)) if m.group(5) else None
        d, w = _range_start(start, mon, int(m.group(2)), end_mon, year)
        if d:
            found.append((m.start(), d, w))
        masked = _mask(masked, m)
    for m in _ISO_RE.finditer(s):
        d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            found.append((m.start(), d, True))
    for m in _US_RE.finditer(masked):
        raw = m.group(4)
        y = int(raw)
        y = y + 2000 if y < 100 else y
        d = _safe_date(y, int(m.group(1)), int(m.group(3)))  # US school: month first
        if not d or not 2000 <= y <= 2100:
            continue
        if len(raw) == 2 and not start - 1 <= int(school_year_of(d).split("-", 1)[0]) <= start + 1:
            continue  # "26-10" style stray digits: implausible for the academic year
        found.append((m.start(), d, len(raw) == 4))
    for m in _EN_RE.finditer(masked):
        d = _safe_date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
        if d:
            found.append((m.start(), d, True))
    for rx in (_EN_DM_RE, _ES_RE):
        for m in rx.finditer(masked):
            d = _safe_date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
            if d:
                found.append((m.start(), d, True))
    out: list[tuple[date, bool]] = []
    seen: set[date] = set()
    for _, d, w in sorted(found, key=lambda x: x[0]):
        if d not in seen:
            seen.add(d)
            out.append((d, w))
    return out


def dates_in(text: str, academic_year: str | None = None) -> list[date]:
    """Every date in a text, in order of appearance (see scan_dates)."""
    return [d for d, _ in scan_dates(text, academic_year)]


def written_dates(text: str) -> list[date]:
    """Only the dates with a 4-digit year written out (in order)."""
    return [d for d, w in scan_dates(text) if w]


def school_year_of(d: date) -> str:
    start = d.year if d.month >= YEAR_START_MONTH else d.year - 1
    return f"{start}-{start + 1}"


def next_year(year: str) -> str:
    a = int(year.split("-", 1)[0])
    return f"{a + 1}-{a + 2}"


def year_bounds(year: str) -> tuple[date, date]:
    a = int(year.split("-", 1)[0])
    return date(a, YEAR_START_MONTH, 1), date(a + 1, YEAR_START_MONTH - 1, 31)


def years_in(text: str) -> list[str]:
    """Academic years named in a text ("2026-2027", "2026-27", "2026/2027")."""
    out: list[str] = []
    for m in _YEAR_RE.finditer(str(text or "")):
        a = int(m.group(1))
        b = m.group(2)
        b = int(b) if len(b) == 4 else (a // 100) * 100 + int(b)
        if b == a + 1:
            y = f"{a}-{b}"
            if y not in out:
                out.append(y)
    return out


def in_summer(today: date, active_year: str) -> bool:
    """After the active year's May term, before its academic year is over (June, July)."""
    _, end = year_bounds(active_year)
    return today.month in SUMMER_MONTHS and today.year == end.year


# ---- discovery ------------------------------------------------------------------------------------


@dataclass
class Candidate:
    url: str
    label: str
    position: int  # index in the listing: evidence only, never the ordering key
    filename: str
    listed_date: date | None
    filename_date: date | None
    is_pdf: bool
    origin: str  # the official page it was listed on

    def evidence(self) -> dict:
        return {
            "listed_on": self.origin,
            "position": self.position,
            "label": self.label[:200],
            "listed_date": self.listed_date.isoformat() if self.listed_date else None,
            "filename_date": self.filename_date.isoformat() if self.filename_date else None,
        }

    def hint_date(self) -> date | None:
        return self.listed_date or self.filename_date


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def same_site(url: str, host: str) -> bool:
    h = host_of(url)
    host = host.lower()
    return bool(h) and (h == host or h.endswith("." + host) or host.endswith("." + h))


# The school's CMS serves the files of its document folders from its own file host (task 0121). A
# PDF there counts as official only when an official page lists it.
FILE_HOSTS = SETTINGS.school_file_hosts
EMBEDDED_MAX = 600  # links read from one page's embedded data


def file_host(url: str) -> bool:
    h = host_of(url)
    return any(h == x or h.endswith("." + x) for x in FILE_HOSTS)


def _nofrag(url: str) -> str:
    return urldefrag(url)[0]


_NUXT_RE = re.compile(r"<script\b[^>]*\bid=[\"']__NUXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)


def embedded_links(html: str, limit: int = EMBEDDED_MAX) -> list[tuple[str, str]]:
    """(href, label) links a page carries only in its embedded data, not as <a href> (task 0121).

    A school site built with Nuxt renders its document folders and page buttons from the
    `__NUXT_DATA__` JSON: a flat array where an object's values are indexes into the array. Read:
    - document files {file_name, file_extension, url} -> (url, file_name); PDFs only,
    - document folders {folder_name, url} -> (url, folder_name),
    - page buttons {title, link} -> (link, title); never a PDF (the site-wide calendar and
      schedule buttons are on every page and are not newsletters).
    Never raises; anything else in the page is ignored."""
    m = _NUXT_RE.search(html or "")
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []
    if not isinstance(data, list):
        return []

    def val(v) -> str | None:
        if isinstance(v, str):
            return v
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(data):
            x = data[v]
            return x if isinstance(x, str) else None
        return None

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for x in data:
        if len(out) >= limit:
            break
        if not isinstance(x, dict):
            continue
        if "file_name" in x and "url" in x:
            url, label = val(x["url"]), val(x["file_name"])
            ext = (val(x.get("file_extension")) or "").lower()
            if not url or not (ext == "pdf" or _is_pdf_href(url)):
                continue
        elif "folder_name" in x and "url" in x:
            url, label = val(x["url"]), val(x["folder_name"])
        elif "link" in x and "title" in x:
            url, label = val(x["link"]), val(x["title"])
            if not url or _is_pdf_href(url):
                continue
        else:
            continue
        if not url or url in seen:
            continue
        seen.add(url)
        out.append((url.strip(), " ".join(str(label or "").split())[:200]))
    return out


_WEEK_RE = re.compile(r"(?<!\d)(\d{1,2})[._/](\d{1,2})\s*-+\s*(\d{1,2})[._/](\d{1,2})(?!\d)")
_WEEK_NAMED_RE = re.compile(
    rf"\b({_MON})\.?[\s_-]+(\d{{1,2}})\s*-+\s*(?:(?:{_MON})\.?[\s_-]+)?(\d{{1,2}})(?!\d)", re.I
)
_YY_RE = re.compile(r"(?<!\d)(\d\d)(\d\d)(?!\d)")
YEAR_TOKEN_SLACK = 2  # a school-year token more than 2 years from the reference year is stray digits


def week_start(text: str, academic_year: str | None) -> date | None:
    """The first day of a week range in a listing label or file name ("3.1- 3.5 News
    2627", "News-3_1-3_5", "News-March-1-5"): month first, the year from a
    "2627"-style school-year token or else the active academic year (August-December = its first
    year). None when there is none."""
    s = unquote(str(text or ""))
    m = _WEEK_RE.search(s)
    if m:
        mon, day = int(m.group(1)), int(m.group(2))
    else:
        n = _WEEK_NAMED_RE.search(s)  # "Newsletter-October-26-30", "Oct 26 - Nov 1"
        if not n:
            return None
        mon, day = MONTHS[n.group(1).lower()], int(n.group(2))
    # review r2b minor (B4): a "2627"-style token counts only when it is plausible: within two
    # years of the active academic year (or of today's when none is given). Stray digits such as
    # "1112" in a label are ignored, so they never misdate or misorder a candidate.
    try:
        ref = int(str(academic_year).split("-", 1)[0]) if academic_year else None
    except ValueError:
        ref = None
    if ref is None:
        ref = int(school_year_of(date.today()).split("-", 1)[0])
    start = None
    for y in _YY_RE.finditer(s):
        a, b = int(y.group(1)), int(y.group(2))
        if b == (a + 1) % 100 and abs(2000 + a - ref) <= YEAR_TOKEN_SLACK:
            start = 2000 + a
            break
    if start is None and academic_year:
        try:
            start = int(str(academic_year).split("-", 1)[0])
        except ValueError:
            start = None
    if start is None:
        return None
    if not 1 <= mon <= 12:
        return None
    return _safe_date(start if mon >= YEAR_START_MONTH else start + 1, mon, day)


def _archive_named(text: str) -> bool:
    return "archive" in str(text or "").lower()


def filename_of(url: str) -> str:
    path = urlsplit(url).path
    return unquote(path.rsplit("/", 1)[-1])[:200]


def _is_pdf_href(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


def candidates(
    page_url: str,
    links: list[tuple[str, str]],
    archive_prefixes: tuple[str, ...] = (),
    academic_year: str | None = None,
) -> list[Candidate]:
    """Newsletter candidates on one official page: PDF links on the school's own site (or its CMS
    file host, FILE_HOSTS), and document links under one of the archive paths (a document page
    that holds the PDF). In listing order (position kept as evidence); the caller orders by date,
    never by position. The page itself (also as `#fragment`) and archive folders under the path
    are not candidates: a folder is followed as an archive page (archive_links), not opened as a
    document."""
    host = host_of(page_url)
    me = _nofrag(page_url)
    out: list[Candidate] = []
    seen: set[str] = set()
    for href, label in links:
        u = _nofrag(urljoin(page_url, (href or "").strip()))
        if urlsplit(u).scheme not in ("http", "https") or u in seen or u == me:
            continue
        pdf = _is_pdf_href(u)
        own = same_site(u, host)
        if not (own or (pdf and file_host(u))):
            continue
        path = urlsplit(u).path
        doc = (
            not pdf
            and own
            and any(
                path.startswith(p)
                and path.rstrip("/") != p.rstrip("/")
                and not _archive_named(f"{label} {path[len(p) :]}")
                for p in archive_prefixes
            )
        )
        if not (pdf or doc):
            continue
        seen.add(u)
        name = filename_of(u)
        # a week range first: "9.7-9.12 ..." read as US M/D/Y would be 2012-07-09
        lw, fw = week_start(label, academic_year), week_start(name, academic_year)
        ld = [lw] if lw else dates_in(label, academic_year)
        fd = [fw] if fw else dates_in(name, academic_year)
        out.append(
            Candidate(
                u, label or "", len(out), name, ld[0] if ld else None, fd[0] if fd else None, pdf, page_url
            )
        )
    return out


def archive_links(page_url: str, links: list[tuple[str, str]], academic_year: str | None = None) -> list[str]:
    """Official links on a grade page to a newsletter archive (same site, 'archive' or
    'newsletter' in the label or path, not a PDF, not the page itself). With `academic_year`, an
    archive that names school years but not that one (last year's folder) is skipped."""
    host = host_of(page_url)
    me = _nofrag(page_url)
    out = []
    for href, label in links:
        u = _nofrag(urljoin(page_url, (href or "").strip()))
        if not same_site(u, host) or _is_pdf_href(u) or u in out or u == me:
            continue
        blob = f"{label} {urlsplit(u).path}".lower()
        if not ("archive" in blob or ("newsletter" in blob and "/documents/" in blob)):
            continue
        if academic_year:
            named = years_in(f"{label} {unquote(urlsplit(u).path)}")
            if named and academic_year not in named:
                continue
        out.append(u)
    return out


@dataclass
class Issue:
    """A fetched PDF with what it says about itself."""

    url: str
    sha256: str
    pages: int
    issue_date: date | None  # the PDF's own date (first date in its first page)
    school_years: list[str]
    grade_named: bool  # the PDF names the child's grade
    candidate: Candidate | None = None
    extra: dict = field(default_factory=dict)
    # Task 0122: the academic year and day the issue is judged against (set by the worker).
    ref_year: str | None = None
    ref_today: date | None = None
    # Review r3: a date in the PDF with its 4-digit year written out (written_date_of). Its school
    # year beats any inferred one; only it (or a named school year) proves a year.
    written_date: date | None = None
    # Task 0123 review: the PDF's issue_date is the start of a week range ("11/2-11/6"), not a lone
    # event date; only then may a future PDF date mark the issue as next week's (issue_range_of).
    issue_range: bool = False

    def dates(self) -> list[date]:
        out = [self.issue_date] if self.issue_date else []
        if self.candidate:
            out += [d for d in (self.candidate.listed_date, self.candidate.filename_date) if d]
        return out

    def _trusted(self, d: date, future: bool) -> bool:
        """Task 0123 review: may this date place the issue in the current window? A listing or
        file-name date always may. The PDF's own first date may when it agrees with one of them or
        is the start of a week range ("November 2-6"); a lone event date ("11/3 picture day") on an
        issue listed 10-05 may not. With no listing or file-name date at all, a past PDF date may
        (it is the only date there is); a future one still needs the week range."""
        c = self.candidate
        hints = [x for x in (c.listed_date, c.filename_date) if x] if c else []
        if d in hints:
            return True
        if d != self.issue_date:
            return False
        if self.issue_range:
            return True
        return not future and not hints

    def best_date(self, academic_year: str | None = None, today: date | None = None) -> date | None:
        """The issue's date. With a reference year (argument or ref_year), task 0122: when the
        PDF, listing and file name dates disagree, the newest PLAUSIBLE one wins (inside that
        academic year, not after today). The PDF's first date can be a later event ("11/23
        Thanksgiving") or stray digits; the listing week then says more. Nothing plausible: the
        old order (PDF date, then listing, then file name), so a last-year issue stays last year.

        Task 0123 (with `today`): a school can post next week's issue early (Stefanie's page listed
        only "November 2-6" on 10-30). Only TRUSTED dates (see _trusted) place an issue in the
        window [today - STALE_DAYS, today + AHEAD_DAYS]. Order, inside the academic year:
        1. the newest trusted date in the current week (today - 6 .. today);
        2. else the newest trusted date in the window;
        3. else the newest trusted date not after today, else any date not after today
           (choose_latest then drops it as stale or untrusted)."""
        year = academic_year or self.ref_year
        today = today or self.ref_today
        if year:
            inyear = [d for d in self.dates() if school_year_of(d) == year]
            if today is None:
                if inyear:
                    return max(inyear)
            else:
                lo, hi = today - timedelta(days=STALE_DAYS), today + timedelta(days=AHEAD_DAYS)
                ok = [d for d in inyear if lo <= d <= hi and self._trusted(d, d > today)]
                week = [d for d in ok if today - timedelta(days=CURRENT_WEEK_DAYS) <= d <= today]
                past = [d for d in inyear if d <= today]
                trusted_past = [d for d in past if self._trusted(d, False)]
                if week:
                    return max(week)
                if ok:
                    return max(ok)
                if trusted_past or past:
                    return max(trusted_past or past)
        if self.issue_date:
            return self.issue_date
        return self.candidate.hint_date() if self.candidate else None

    def date_source(self, academic_year: str | None = None, today: date | None = None) -> str | None:
        d = self.best_date(academic_year, today)
        if d is None:
            return None
        return "issue_date" if d == self.issue_date else "listing"

    def year(self, academic_year: str | None = None, today: date | None = None) -> str | None:
        if self.school_years:
            return self.school_years[0]
        if self.written_date:
            return school_year_of(self.written_date)
        d = self.best_date(academic_year, today)
        return school_year_of(d) if d else None

    def evidence(self) -> dict:
        ev = self.candidate.evidence() if self.candidate else {}
        ev.update(
            {
                "issue_date": self.issue_date.isoformat() if self.issue_date else None,
                "school_years_in_pdf": self.school_years,
                "grade_named": self.grade_named,
                "chosen_by": self.date_source(),
            }
        )
        return ev


def issue_meta(
    first_page_text: str, all_text: str, grade: str, academic_year: str | None = None
) -> tuple[date | None, list[str], bool]:
    """(issue date, academic years named, grade named) from a PDF's own text. Dates are read
    against `academic_year` (task 0122: week ranges, stray 2-digit years)."""
    head = (first_page_text or "")[:3000]
    years = years_in(head) or years_in((all_text or "")[:20000])
    # review r3 should-fix 2: a written-out year beats the inferred one. Year-less dates are placed
    # in the school year the PDF names, else in the written date's year, else in `academic_year`.
    wd = written_date_of(head, years[0] if years else academic_year)
    ref = years[0] if years else (school_year_of(wd) if wd else academic_year)
    ds = dates_in(head, ref)
    return (ds[0] if ds else None), years, grade_named(all_text or "", grade)


def written_date_of(first_page_text: str, academic_year: str | None = None) -> date | None:
    """The PDF's date with a 4-digit year written out: the first one inside `academic_year`, else
    the first one at all (its other school year then excludes the issue), else None."""
    ws = written_dates((first_page_text or "")[:3000])
    inside = [d for d in ws if academic_year and school_year_of(d) == academic_year]
    return (inside or ws or [None])[0]


def grade_words(grade: str) -> tuple[str, ...]:
    try:
        n = int(grade)
    except (TypeError, ValueError):
        return (str(grade).lower(),)
    return ORDINALS.get(n, (f"{n}th",)) + (f"grade {n}",)


def grade_named(text: str, grade: str) -> bool:
    t = (text or "").lower()
    for w in grade_words(grade):
        if w.startswith("grade "):
            if re.search(rf"\bgrade\s*{re.escape(w.split()[1])}\b", t):
                return True
        elif re.search(rf"\b{re.escape(w)}[\s-]*grade", t):
            return True
    return False


def choose_latest(
    issues: list[Issue], academic_year: str, today: date | None = None
) -> tuple[Issue | None, str]:
    """The current applicable issue and why. Applicable: its own school year (or the year of its
    best date) is `academic_year`. Listing position is never used; equal dates keep the
    PDF-dated one.

    With `today` (task 0123): this week's issue (week start today - 6 .. today) wins if there is
    one (the owner: prefer the current week over next week). Else the NEWEST issue whose week
    starts in [today - STALE_DAYS, today + AHEAD_DAYS] (10-19 and 11-02 on 10-30: 11-02). Nothing
    in that window is ever chosen: the caller then says there is no current newsletter."""
    y, t = academic_year, today

    def bd(i: Issue) -> date | None:
        return i.best_date(y, t)

    dated = [i for i in issues if bd(i) is not None]
    if not issues:
        return None, "no issue found"
    if not dated:
        return None, "no issue has a date (listing, file name or the PDF itself)"
    ok = [i for i in dated if i.year(y, t) == academic_year]
    if not ok:
        years = sorted({i.year(y, t) or "?" for i in dated})
        return None, f"no issue for {academic_year} (found {', '.join(years)})"

    def src(i: Issue) -> str:
        return "the PDF date" if i.date_source(y, t) == "issue_date" else "the listing date"

    def newest(xs: list[Issue]) -> Issue:
        return max(xs, key=lambda i: (bd(i), i.date_source(y, t) == "issue_date"))

    if today is None:
        best = newest(ok)
        return best, f"newest by {src(best)} {bd(best)}"
    lo, hi = today - timedelta(days=STALE_DAYS), today + timedelta(days=AHEAD_DAYS)
    # only a trusted date (Issue._trusted) places an issue in the window; the rest are judged stale
    cand = [i for i in ok if lo <= bd(i) <= hi and i._trusted(bd(i), bd(i) > today)]
    week = [i for i in cand if bd(i) >= today - timedelta(days=CURRENT_WEEK_DAYS) and bd(i) <= today]
    if week:
        best = newest(week)
        return best, f"this week's issue, newest by {src(best)} {bd(best)}"
    window = cand
    if window:
        best = newest(window)
        if bd(best) > today:
            return best, f"next week's issue (posted early), by {src(best)} {bd(best)}"
        return best, f"newest by {src(best)} {bd(best)}"
    loose = [i for i in ok if lo <= bd(i) <= hi]
    if loose:
        return None, (
            f"no current newsletter: the only recent date ({min(bd(i) for i in loose)}) is an event inside "
            "an issue, not its week"
        )
    latest = max(bd(i) for i in ok)
    if latest < lo:
        return None, (
            f"the newest issue on the school's site is dated {latest}, more than {STALE_DAYS} days ago; "
            "not using it"
        )
    return (
        None,
        f"the only issues are dated more than {AHEAD_DAYS} days ahead (earliest {min(bd(i) for i in ok)})",
    )


def issue_range_of(first_page_text: str, issue_date: date | None, academic_year: str | None = None) -> bool:
    """Task 0123 review: True when `issue_date` (issue_meta's first date) is the start of a week range
    on page 1 ("11/2-11/6", "November 2-6"), read with the same reference year issue_meta used."""
    if issue_date is None:
        return False
    head = (first_page_text or "")[:3000]
    years = years_in(head)
    wd = written_date_of(head, years[0] if years else academic_year)
    ref = years[0] if years else (school_year_of(wd) if wd else academic_year)
    s = unquote(head)
    start = _year_start(ref)
    for m in _RANGE_RE.finditer(s):
        raw = m.group(6)
        year = int(raw) if raw and len(raw) == 4 else None
        if _range_start(start, int(m.group(1)), int(m.group(3)), int(m.group(4)), year)[0] == issue_date:
            return True
    for m in _EN_RANGE_RE.finditer(s):
        mon = MONTHS[m.group(1).lower()]
        end_mon = MONTHS[m.group(3).lower()] if m.group(3) else mon
        year = int(m.group(5)) if m.group(5) else None
        if _range_start(start, mon, int(m.group(2)), end_mon, year)[0] == issue_date:
            return True
    return False


def stale_newest(issues: list[Issue], academic_year: str, today: date | None) -> str | None:
    """Task 0123: the newest date (ISO) of this year's issues when every one is older than
    STALE_DAYS, else None. choose_latest then picked nothing; the notice names this date."""
    if today is None:
        return None
    ds = [
        d
        for i in issues
        if (d := i.best_date(academic_year, today)) and i.year(academic_year, today) == academic_year
    ]
    if ds and max(ds) < today - timedelta(days=STALE_DAYS):
        return max(ds).isoformat()
    return None


def order_for_fetch(cands: list[Candidate], known_urls: set[str], limit: int) -> list[Candidate]:
    """Which candidates to download this run: the newest by listing/file-name date first, then the
    undated ones (their PDF may carry the date), new addresses before known ones. Position is the
    last tie-breaker only (stable)."""

    def key(c: Candidate):
        d = c.hint_date()
        return (0 if d else 1, -(d.toordinal() if d else 0), 1 if c.url in known_urls else 0, c.position)

    return sorted(cands, key=key)[:limit]


# ---- grade progression ----------------------------------------------------------------------------


def grade_links(links: list[tuple[str, str]], grade: str, page_url: str) -> list[str]:
    """Official navigation links (same site) whose LABEL names `grade` as a grade page. The href is
    returned exactly as published (joined to the page only when relative)."""
    host = host_of(page_url)
    out = []
    for href, label in links:
        u = urljoin(page_url, (href or "").strip())
        if not same_site(u, host) or _is_pdf_href(u):
            continue
        lab = " ".join(str(label or "").split())
        if lab and len(lab) <= 60 and grade_named(lab, grade) and u not in out:
            out.append(u)
    return out


def digit_edits(url: str) -> set[str]:
    """Every URL one could make from `url` by changing one digit (what we must never do)."""
    out = set()
    for m in re.finditer(r"\d", url):
        for d in "0123456789":
            if d != m.group(0):
                out.add(url[: m.start()] + d + url[m.end() :])
    return out


@dataclass
class Progression:
    action: str  # keep | summer | activate | review
    reason: str
    evidence: dict = field(default_factory=dict)


def progression(
    *,
    today: date,
    active_year: str,
    upcoming_grade: str | None,
    upcoming_links: list[str],
    upcoming_issues: list[Issue],
) -> Progression:
    """Decide the enrollment change. Activation needs ALL of: today is past the active year's
    end; an official link to the upcoming grade's page (found in the school's navigation); an issue
    listed on that page whose own school year (or its date's year) is the next year, dated in that
    year and not after today. May, June or July alone is never proof."""
    nxt = next_year(active_year)
    start, _ = year_bounds(nxt)
    if upcoming_grade is None:
        return Progression("keep", "no upcoming grade on file")
    if today < start:
        if in_summer(today, active_year):
            return Progression("summer", f"summer: {active_year} has ended, {nxt} has not started")
        return Progression("keep", f"{active_year} is the current year")
    if not upcoming_links:
        return Progression(
            "review", f"{nxt} has started but no official link to grade {upcoming_grade} was found"
        )

    # review r3 blocker: an inferred year never proves the new year. Only a school year the PDF
    # names, or a date with its 4-digit year written out, counts; a year-less "8/23-8/27" read
    # against next year (PDF text or listing week) is not evidence.
    def proof(i: Issue) -> date | None:
        w = i.written_date if i.written_date and school_year_of(i.written_date) == nxt else None
        if i.school_years:
            if i.school_years[0] != nxt:
                return None
            d = w or i.best_date()
        elif w:
            d = w
        else:
            return None
        return d if d is not None and start <= d <= today else None

    good = [i for i in upcoming_issues if proof(i) is not None]
    if not good:
        return Progression(
            "review",
            f"grade {upcoming_grade} page found but no {nxt} issue verifies the new year yet",
            {"links": upcoming_links[:3]},
        )
    best = max(good, key=proof)
    return Progression(
        "activate",
        f"grade {upcoming_grade} for {nxt} verified by the school's own page and issue",
        {
            "page": upcoming_links[0],
            "issue_url": best.url,
            "issue_sha256": best.sha256,
            "issue_date": proof(best).isoformat(),
            "school_years_in_pdf": best.school_years,
            "written_date": best.written_date.isoformat() if best.written_date else None,
        },
    )


# ---- structure fingerprint -------------------------------------------------------------------------


def structure(
    *, title: str, links: list[tuple[str, str]], page_url: str, grade: str, archive_prefixes=()
) -> dict:
    """Coarse page features. A change between runs means the page was reorganised: review."""
    cands = candidates(page_url, links, tuple(archive_prefixes))
    return {
        "has_newsletters": bool(cands) or bool(archive_links(page_url, links)),
        "names_grade": grade_named(f"{title} {page_url}", grade),
    }


def structure_sha(features: dict) -> str:
    return hashlib.sha256(json.dumps(features, sort_keys=True).encode()).hexdigest()


# ---- items: keys and comparison --------------------------------------------------------------------

SECTIONS = ("news", "events", "supplies", "forms", "payments", "deadlines")
ACTIONABLE = ("events", "supplies", "forms", "payments", "deadlines")
_WORD_RE = re.compile(r"[a-z0-9áéíóúñü]+")


def topic_key(section: str, text: str) -> str:
    words = [w for w in _WORD_RE.findall((text or "").lower()) if not w.isdigit()][:6]
    return hashlib.sha256(f"{section}|{' '.join(words)}".encode()).hexdigest()[:16]


def item_key(it: dict) -> str:
    words = " ".join(_WORD_RE.findall(str(it.get("text") or "").lower()))
    raw = f"{it.get('section')}|{words}|{it.get('date')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def compare(new_items: list[dict], old_items: list[dict], today: date) -> dict:
    """{"new": [keys], "changed": [{"key", "was"}], "overdue": [old items]} against the previous
    issue. Changed = same topic, other date. Overdue = an old deadline, form or payment whose date
    has passed and that the new issue no longer lists."""
    old_by_topic = {topic_key(o.get("section", ""), o.get("text", "")): o for o in old_items}
    old_keys = {o.get("key") or item_key(o) for o in old_items}
    new_topics = set()
    out = {"new": [], "changed": [], "overdue": []}
    for it in new_items:
        k = it.get("key") or item_key(it)
        t = topic_key(it.get("section", ""), it.get("text", ""))
        new_topics.add(t)
        if k in old_keys:
            continue
        prev = old_by_topic.get(t)
        if prev is not None and prev.get("date") != it.get("date"):
            out["changed"].append({"key": k, "was": prev.get("date")})
        elif prev is None:
            out["new"].append(k)
    for o in old_items:
        if o.get("section") not in ("deadlines", "forms", "payments") or not o.get("date"):
            continue
        try:
            d = date.fromisoformat(str(o["date"])[:10])
        except ValueError:
            continue
        if d < today and topic_key(o.get("section", ""), o.get("text", "")) not in new_topics:
            out["overdue"].append(o)
    return out
