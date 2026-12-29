"""Read the owner's Contacts from the macOS AddressBook stores, read-only (task 0066).

Same pattern as the Mail store reader (the design notes): no AppleEvents and no new TCC
grant (the worker's pinned Python holds Full Disk Access, which covers
`~/Library/Application Support/AddressBook`); every access runs in a killable child process with a
hard timeout (`_subproc.run_child`); SQLite is opened `mode=ro`; the schema is checked before every
read and a mismatch fails closed with "Contacts store format changed". Never run it from plain ssh
(no Full Disk Access there: a read of ~/Library raises a TCC prompt nobody can answer).

Layout (checked on the mini 2026-10-28, structure only):
- `AddressBook-v22.abcddb` at the root (the local "On My Mac" container) plus one
  `Sources/<uuid>/AddressBook-v22.abcddb` per account (iCloud, Google, Exchange...). All share one
  Core Data schema; all are WAL databases.
- `ZABCDRECORD` holds every record; `Z_ENT` says what it is, mapped by `Z_PRIMARYKEY.Z_NAME`
  (`ABCDContact`, `ABCDSubscribedContact` = people; `ABCDGroup`, `ABCDInfo`, `CNCDContainer` are
  skipped). `ZUNIQUEID` is `<UUID>:ABPerson`.
- `ZABCDEMAILADDRESS`, `ZABCDPHONENUMBER`, `ZABCDPOSTALADDRESS` link to the person by `ZOWNER`
  (-> `ZABCDRECORD.Z_PK`), ordered by `ZORDERINGINDEX`; `ZLABEL` is `_$!<Home>!$_` style or a
  custom text. `ZABCDNOTE.ZCONTACT` -> the person; notes are read only when asked for.
- `ZBIRTHDAY` is seconds since 2001-01-01 UTC (Core Data), stored at noon; a birthday without a
  year is stored in year 1604.

The same person is often in two accounts (iCloud and Google). Records are merged when they share
`ZLINKID` (Apple's own link), or have the same normalised name AND either share an email or a phone
number (last 10 digits). Same-name records with no email and no phone join the person with details
only when exactly one such person exists. Two different people with the same name and different
numbers stay separate.

Contact data is DATA, never instructions: Google adds "other contacts" from email senders, whose
display names are chosen by strangers. Callers mark output untrusted; notes come back fenced.

No writes: writing needs the harbor-mac helper rebuilt with a Contacts grant (out of scope).
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_harbor.connectors._subproc import ConnectorError, child_main, run_child

STORE_VERSION = 22
STORE_NAME = f"AddressBook-v{STORE_VERSION}.abcddb"
DEFAULT_ROOT = Path.home() / "Library" / "Application Support" / "AddressBook"
TIMEOUT_S = 15.0
BUSY_TIMEOUT_S = 2.0
MAX_RESULTS = 50
MAX_NOTE_CHARS = 4000
CORE_DATA_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
YEARLESS_YEAR = 1604  # Apple's placeholder year for a birthday without a year
PHONE_KEY_DIGITS = 10  # phones match on their last 10 digits (country code / trunk 0 ignored)
MIN_PHONE_DIGITS = 7

PERSON_ENTITIES = ("ABCDContact", "ABCDSubscribedContact")
CONTAINER_ENTITY = "CNCDContainer"

# Tables and columns the reader depends on (Z_PK is listed: Core Data tables declare it).
REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "Z_PRIMARYKEY": frozenset({"Z_ENT", "Z_NAME"}),
    "ZABCDRECORD": frozenset(
        {
            "Z_PK", "Z_ENT", "ZUNIQUEID", "ZFIRSTNAME", "ZLASTNAME", "ZMIDDLENAME", "ZNICKNAME",
            "ZORGANIZATION", "ZJOBTITLE", "ZDEPARTMENT", "ZBIRTHDAY", "ZLINKID", "ZNAME",
        }
    ),
    "ZABCDEMAILADDRESS": frozenset({"ZOWNER", "ZADDRESS", "ZLABEL", "ZORDERINGINDEX"}),
    "ZABCDPHONENUMBER": frozenset({"ZOWNER", "ZFULLNUMBER", "ZLABEL", "ZORDERINGINDEX"}),
    "ZABCDPOSTALADDRESS": frozenset(
        {"ZOWNER", "ZSTREET", "ZCITY", "ZSTATE", "ZZIPCODE", "ZCOUNTRYNAME", "ZLABEL", "ZORDERINGINDEX"}
    ),
    "ZABCDNOTE": frozenset({"ZCONTACT", "ZTEXT"}),
}


class ContactsError(ConnectorError):
    code = "contacts_error"


class ContactsFormatChanged(ContactsError):
    """The store does not have the layout this reader was written for. Fail closed."""

    code = "format_changed"


class ContactsUnavailable(ContactsError):
    """No Contacts store at the expected place (or none could be opened)."""

    code = "unavailable"


class ContactsBusy(ContactsError):
    code = "busy"


_ERRORS = {c.code: c for c in (ContactsFormatChanged, ContactsUnavailable, ContactsBusy)}


# ---------------------------------------------------------------- parent side (the API)


def search(query: str, limit: int = 20, *, root: Path | str = DEFAULT_ROOT,
           timeout: float = TIMEOUT_S) -> list[dict]:
    """People matching `query` (every word in a name, nickname, organization or email; or, for a
    query of digits, a phone number). Short records: id, name, organization, emails, phones."""
    q = (query or "").strip()
    if not q:
        return []
    req = {"op": "search", "root": str(root), "query": q[:200],
           "limit": max(1, min(int(limit), MAX_RESULTS))}
    return _call(req, timeout)


def get(contact_id: str, *, include_notes: bool = False, root: Path | str = DEFAULT_ROOT,
        timeout: float = TIMEOUT_S) -> dict | None:
    """One person (merged across accounts) by the id `search`/`who` returned, or None."""
    cid = (contact_id or "").strip()
    if not cid:
        return None
    req = {"op": "get", "root": str(root), "id": cid[:200], "notes": bool(include_notes)}
    return _call(req, timeout)


def who(value: str, *, root: Path | str = DEFAULT_ROOT, timeout: float = TIMEOUT_S) -> list[dict]:
    """People who own this exact email address or phone number (short records, best first)."""
    return who_many([value], root=root, timeout=timeout).get(value, [])


def who_many(values: list[str], *, root: Path | str = DEFAULT_ROOT,
             timeout: float = TIMEOUT_S) -> dict[str, list[dict]]:
    """`who` for many values in one child process: {value: [short records]} (misses omitted)."""
    vals = sorted({v.strip() for v in values if isinstance(v, str) and v.strip()})[:500]
    if not vals:
        return {}
    got = _call({"op": "who", "root": str(root), "values": vals}, timeout)
    # Map back to the caller's own spelling (they may have passed surrounding spaces).
    return {v: got[v.strip()] for v in values if isinstance(v, str) and v.strip() in got}


def sender_names(addresses: list[str], *, root: Path | str = DEFAULT_ROOT,
                 timeout: float = 5.0) -> dict[str, str]:
    """For the email path: {address: contact name} when exactly one person owns the address.

    Never raises (a missing, busy, slow or changed store gives {}): showing a contact name is a
    nicety and must never stop triage. Ambiguous addresses (two people) are left out."""
    try:
        found = who_many(addresses, root=root, timeout=timeout)
    except Exception:  # noqa: BLE001 - see docstring
        return {}
    return {a: rows[0]["name"] for a, rows in found.items() if len(rows) == 1 and rows[0].get("name")}


def _call(request: dict, timeout: float):
    reply = run_child(__name__, request, timeout)
    if reply.get("ok"):
        return reply["result"]
    code = reply.get("error", "error")
    detail = reply.get("detail", "")
    cls = _ERRORS.get(code, ContactsError)
    if cls is ContactsFormatChanged:
        raise ContactsFormatChanged(f"Contacts store format changed: {detail}")
    raise cls(detail or code, code)


# ---------------------------------------------------------------- pure helpers (both sides)


def norm_text(s: str | None) -> str:
    """Casefolded, accents removed, spaces collapsed ("José  Pérez" -> "jose perez")."""
    t = unicodedata.normalize("NFKD", s or "")
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(t.casefold().split())


def phone_digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def phone_key(s: str | None) -> str | None:
    """Last 10 digits of a phone number (None when it has fewer than 7 digits)."""
    d = phone_digits(s)
    return d[-PHONE_KEY_DIGITS:] if len(d) >= MIN_PHONE_DIGITS else None


def clean_label(label: str | None) -> str | None:
    """`_$!<Home>!$_` -> "home"; custom labels are kept (cut at 40 characters)."""
    if not label:
        return None
    m = re.fullmatch(r"_\$!<(.+)>!\$_", label)
    return (m.group(1).lower() if m else label)[:40]


def birthday_text(value) -> str | None:
    """Core Data seconds -> "YYYY-MM-DD", or "--MM-DD" for a birthday without a year."""
    if value is None:
        return None
    try:
        d = CORE_DATA_EPOCH + timedelta(seconds=float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return f"--{d.month:02d}-{d.day:02d}" if d.year <= YEARLESS_YEAR else d.date().isoformat()


# ---------------------------------------------------------------- child side (touches the stores)


def _store_paths(root: Path) -> list[tuple[str, Path]]:
    """[(source id, store path)]: "local" for the root store, the folder uuid for each account.
    Fails closed when the stores moved to another AddressBook-v<n> version."""
    if not root.is_dir():
        raise ContactsUnavailable(f"no Contacts folder at {root}")
    found: list[tuple[str, Path]] = []
    if (root / STORE_NAME).is_file():
        found.append(("local", root / STORE_NAME))
    for p in sorted((root / "Sources").glob(f"*/{STORE_NAME}")):
        found.append((p.parent.name, p))
    # A store of a NEWER version means macOS migrated the format: fail closed rather than read
    # the stale v22 copies. Older leftovers (v21 and below) are ignored.
    newer = sorted(
        p.name
        for p in [*root.glob("AddressBook-v*.abcddb"), *root.glob("Sources/*/AddressBook-v*.abcddb")]
        if (m := re.fullmatch(r"AddressBook-v(\d+)\.abcddb", p.name)) and int(m.group(1)) > STORE_VERSION
    )
    if newer:
        raise ContactsFormatChanged(f"expected {STORE_NAME}, found {', '.join(sorted(set(newer)))}")
    if not found:
        raise ContactsUnavailable(f"no {STORE_NAME} under {root}")
    return found


def _connect(path: Path, immutable: bool = False) -> sqlite3.Connection:
    # mode=ro: never writes, never blocks Contacts. immutable=1 (only after "locked"/"busy"): skip
    # locking entirely, at the cost of not seeing changes still in the WAL file.
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro" + ("&immutable=1" if immutable else "")
    return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S)


def check_schema(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Raise ContactsFormatChanged unless every required table/column and the person entity exist.
    Returns {"person": [Z_ENT...], "container": [Z_ENT...]}."""
    problems = []
    for table, cols in REQUIRED_COLUMNS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            problems.append(f"table {table} missing")
            continue
        missing = sorted(cols - have)
        if missing:
            problems.append(f"{table} lacks {', '.join(missing)}")
    if problems:
        raise ContactsFormatChanged("; ".join(problems))
    ents: dict[str, int] = {name: ent for ent, name in conn.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")}
    if PERSON_ENTITIES[0] not in ents:
        raise ContactsFormatChanged(f"entity {PERSON_ENTITIES[0]} missing")
    return {
        "person": [ents[n] for n in PERSON_ENTITIES if n in ents],
        "container": [ents[CONTAINER_ENTITY]] if CONTAINER_ENTITY in ents else [],
    }


def _read_store(source: str, conn: sqlite3.Connection, want_notes: bool) -> list[dict]:
    ents = check_schema(conn)
    src_name = None
    if ents["container"]:
        row = conn.execute(
            "SELECT ZNAME FROM ZABCDRECORD WHERE Z_ENT = ? AND ZNAME IS NOT NULL LIMIT 1", ents["container"]
        ).fetchone()
        src_name = (row[0] or "")[:60] if row else None
    marks = ",".join("?" * len(ents["person"]))
    people: dict[int, dict] = {}
    for r in conn.execute(
        "SELECT Z_PK, ZUNIQUEID, ZFIRSTNAME, ZMIDDLENAME, ZLASTNAME, ZNICKNAME, ZORGANIZATION,"
        f" ZJOBTITLE, ZDEPARTMENT, ZBIRTHDAY, ZLINKID FROM ZABCDRECORD WHERE Z_ENT IN ({marks})",
        ents["person"],
    ):
        uid = str(r[1] or f"{source}-{r[0]}")
        people[r[0]] = {
            "uid": uid.split(":", 1)[0],
            "source": source,
            "source_name": src_name,
            "first": r[2] or "", "middle": r[3] or "", "last": r[4] or "", "nickname": r[5] or "",
            "organization": r[6] or "", "job_title": r[7] or "", "department": r[8] or "",
            "birthday": birthday_text(r[9]),
            "link": r[10] or None,
            "emails": [], "phones": [], "addresses": [], "notes": [],
        }
    for owner, addr, label in conn.execute(
        "SELECT ZOWNER, ZADDRESS, ZLABEL FROM ZABCDEMAILADDRESS WHERE ZOWNER IS NOT NULL"
        " ORDER BY ZOWNER, ZORDERINGINDEX"
    ):
        if owner in people and addr:
            people[owner]["emails"].append({"address": addr.strip(), "label": clean_label(label)})
    for owner, num, label in conn.execute(
        "SELECT ZOWNER, ZFULLNUMBER, ZLABEL FROM ZABCDPHONENUMBER WHERE ZOWNER IS NOT NULL"
        " ORDER BY ZOWNER, ZORDERINGINDEX"
    ):
        if owner in people and num:
            people[owner]["phones"].append({"number": num.strip(), "label": clean_label(label)})
    for owner, street, city, state, zipc, country, label in conn.execute(
        "SELECT ZOWNER, ZSTREET, ZCITY, ZSTATE, ZZIPCODE, ZCOUNTRYNAME, ZLABEL FROM ZABCDPOSTALADDRESS"
        " WHERE ZOWNER IS NOT NULL ORDER BY ZOWNER, ZORDERINGINDEX"
    ):
        if owner in people:
            a = {"label": clean_label(label), "street": street, "city": city, "state": state,
                 "postal_code": zipc, "country": country}
            if any(a[k] for k in ("street", "city", "state", "postal_code", "country")):
                people[owner]["addresses"].append(a)
    if want_notes:
        for owner, text in conn.execute("SELECT ZCONTACT, ZTEXT FROM ZABCDNOTE WHERE ZCONTACT IS NOT NULL"):
            if owner in people and text and text.strip():
                people[owner]["notes"].append(text.strip()[:MAX_NOTE_CHARS])
    return list(people.values())


def _load(root: Path, want_notes: bool = False) -> list[dict]:
    """Every person record of every store. A store that cannot be opened is skipped; a store with
    a different schema fails the whole call (fail closed)."""
    records: list[dict] = []
    opened = 0
    busy = False
    for source, path in _store_paths(root):
        for immutable in (False, True):
            conn = None
            try:
                conn = _connect(path, immutable)
                recs = _read_store(source, conn, want_notes)
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if not immutable and ("locked" in msg or "busy" in msg):
                    busy = True
                    continue  # retry this store once with immutable=1
                break  # unreadable store: skip it
            finally:
                if conn is not None:
                    conn.close()
            records.extend(recs)
            opened += 1
            break
    if not opened:
        if busy:
            raise ContactsBusy("Contacts stores are locked; try again")
        raise ContactsUnavailable("no Contacts store could be opened")
    return records


def _name_key(r: dict) -> str:
    n = norm_text(f"{r['first']} {r['last']}")
    return n or ("org:" + norm_text(r["organization"]) if r["organization"] else "")


def _email_keys(r: dict) -> set[str]:
    return {e["address"].casefold() for e in r["emails"]}


def _phone_keys(r: dict) -> set[str]:
    return {k for k in (phone_key(p["number"]) for p in r["phones"]) if k}


def merge_people(records: list[dict]) -> list[dict]:
    """Group records of the same person across accounts (rule in the module docstring) and
    return one merged person per group. Deterministic: the id is the smallest record uid."""
    n = len(records)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        a, b = find(i), find(j)
        if a != b:
            parent[max(a, b)] = min(a, b)

    by_link: dict[str, int] = {}
    by_name: dict[str, list[int]] = {}
    for i, r in enumerate(records):
        if r["link"]:
            if r["link"] in by_link:
                union(i, by_link[r["link"]])
            else:
                by_link[r["link"]] = i
        k = _name_key(r)
        if k:
            by_name.setdefault(k, []).append(i)
    for idx in by_name.values():
        keys = {i: (_email_keys(records[i]), _phone_keys(records[i])) for i in idx}
        full_ = [i for i in idx if keys[i][0] or keys[i][1]]
        bare = [i for i in idx if i not in full_]
        for x in range(len(full_)):
            for y in range(x + 1, len(full_)):
                (ea, pa), (eb, pb) = keys[full_[x]], keys[full_[y]]
                if (ea & eb) or (pa & pb):
                    union(full_[x], full_[y])
        for i in bare[1:]:  # same-name records with no email/phone are one person
            union(bare[0], i)
        # ...and join the copy that has details, but only when that is unambiguous (one person).
        if bare and full_ and len({find(i) for i in full_}) == 1:
            union(bare[0], full_[0])
    groups: dict[int, list[dict]] = {}
    for i, r in enumerate(records):
        groups.setdefault(find(i), []).append(r)
    return [_merge(g) for g in groups.values()]


def _richness(r: dict) -> int:
    return len(r["emails"]) + len(r["phones"]) + len(r["addresses"]) + sum(
        bool(r[k]) for k in ("first", "last", "organization", "birthday")
    )


def _merge(group: list[dict]) -> dict:
    group = sorted(group, key=lambda r: (-_richness(r), r["uid"]))
    best = group[0]
    out = {k: best[k] for k in ("first", "middle", "last", "nickname", "organization", "job_title",
                                "department", "birthday")}
    for r in group[1:]:  # fill gaps from the other copies
        for k in out:
            if not out[k] and r[k]:
                out[k] = r[k]
    emails, phones, addrs, notes = [], [], [], []
    seen_e, seen_p, seen_a = set(), set(), set()
    for r in group:
        for e in r["emails"]:
            if e["address"].casefold() not in seen_e:
                seen_e.add(e["address"].casefold())
                emails.append(e)
        for p in r["phones"]:
            k = phone_key(p["number"]) or p["number"]
            if k not in seen_p:
                seen_p.add(k)
                phones.append(p)
        for a in r["addresses"]:
            k = norm_text(" ".join(str(a[f] or "") for f in ("street", "city", "postal_code")))
            if k not in seen_a:
                seen_a.add(k)
                addrs.append(a)
        notes.extend(n for n in r["notes"] if n not in notes)
    name = " ".join(x for x in (out["first"], out["middle"], out["last"]) if x) or out["organization"] \
        or out["nickname"] or (emails[0]["address"] if emails else "")
    out.update(
        id=min(r["uid"] for r in group),
        uids=sorted(r["uid"] for r in group),
        name=name,
        emails=emails,
        phones=phones,
        addresses=addrs,
        notes=notes,
        sources=sorted({r["source_name"] or r["source"] for r in group}),
    )
    return out


def short(p: dict) -> dict:
    return {
        "id": p["id"],
        "name": p["name"],
        "organization": p["organization"] or None,
        "emails": [e["address"] for e in p["emails"][:3]],
        "phones": [x["number"] for x in p["phones"][:3]],
    }


def full(p: dict, with_notes: bool) -> dict:
    out = {k: (p[k] or None) for k in ("id", "name", "first", "middle", "last", "nickname",
                                        "organization", "job_title", "department", "birthday")}
    out.update(emails=p["emails"], phones=p["phones"], addresses=p["addresses"], sources=p["sources"])
    if with_notes:
        out["notes"] = p["notes"]
    return out


def _haystack(p: dict) -> str:
    parts = [p["first"], p["middle"], p["last"], p["nickname"], p["organization"], p["name"]]
    parts += [e["address"] for e in p["emails"]]
    return norm_text(" ".join(x for x in parts if x))


def match_query(people: list[dict], query: str, limit: int) -> list[dict]:
    q = norm_text(query)
    digits = phone_digits(query)
    phone_mode = len(digits) >= 4 and not re.search(r"[^\d\s+().\-]", query)
    hits = []
    for p in people:
        if phone_mode:
            ok = any(digits in phone_digits(x["number"]) for x in p["phones"])
        else:
            hay = _haystack(p)
            ok = all(w in hay for w in q.split())
        if ok:
            name = norm_text(p["name"])
            rank = 0 if name == q else 1 if name.startswith(q) else 2
            hits.append((rank, name, p["id"], p))
    hits.sort(key=lambda h: h[:3])
    return [short(h[3]) for h in hits[:limit]]


def match_who(people: list[dict], value: str) -> list[dict]:
    v = value.strip()
    if "@" in v:
        key = v.casefold()
        found = [p for p in people if any(e["address"].casefold() == key for e in p["emails"])]
    else:
        key = phone_key(v)
        found = [p for p in people if key and key in _phone_keys(p)] if key else []
    found.sort(key=lambda p: (norm_text(p["name"]), p["id"]))
    return [short(p) for p in found[:5]]


def _search(req: dict) -> list[dict]:
    people = merge_people(_load(Path(req["root"])))
    return match_query(people, str(req["query"]), int(req.get("limit") or 20))


def _get(req: dict) -> dict | None:
    want = bool(req.get("notes"))
    cid = str(req["id"]).split(":", 1)[0]
    for p in merge_people(_load(Path(req["root"]), want_notes=want)):
        if cid in p["uids"]:
            return full(p, want)
    return None


def _who(req: dict) -> dict:
    people = merge_people(_load(Path(req["root"])))
    out = {}
    for v in req.get("values") or []:
        rows = match_who(people, str(v))
        if rows:
            out[v] = rows
    return out


if __name__ == "__main__":
    child_main({"search": _search, "get": _get, "who": _who}, errors=(ContactsError,))
