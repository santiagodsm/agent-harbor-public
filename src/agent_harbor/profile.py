"""A person's profile: how they write and what they prefer (task 0070; the design notes).

Plain code over agent.sqlite (migration 0026), no process, no model, no network (CLAUDE.md Rule 1).
Telegram-neutral: cards and buttons are queued through the outbox like every coordinator message.

- Content: JSON {section: [line, ...]} over SECTIONS. Every line passes `check_line`: one short
  line, no secret-looking text, no address, link, phone or long number. Size caps per line, per
  section and in total.
- Versions: `profile_version` rows are never edited. The current profile is the newest row of a
  person. Approving a proposal writes a new version; Undo writes a new version with the content
  of the one before, so any change can be undone and the history stays whole.
- Proposals (`profile_proposal`): from the weekly Sent-mail learning run, from corrections, from
  Shelly's engine tool (he said "forget X" / "change Y") and from /profile commands. Nothing
  changes until the person taps Approve on the proposal's card. The button is bound to a sha256
  of the exact change; only the person's own Telegram user, in his private chat, can press it
  (re-checked here). Text in an email or a web page can at most create a proposal; it can never
  approve one.
- Corrections (`profile_correction`): he replied to an email card with what to change, rejected
  a drafted email, or told Shelly "I wouldn't say it like that". The next learning run reads
  them, then they are marked used.
- Loading: `lease_text` (inside the repository's lease transaction) gives chat/act sessions the
  compact profile of the chat's person; `writing_text` gives mail triage the writing part for its
  reply drafts. Both are capped (COMPACT_MAX_CHARS, WRITING_MAX_CHARS).

Per person (FAMILY_PHASE): `profile_person` maps a person to the Telegram user whose sessions load
the profile. Today only the owner has one.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass

SECTIONS: tuple[tuple[str, str], ...] = (
    ("identity", "Identity"),
    ("voice_en", "Voice in English"),
    ("voice_es", "Voice in Spanish (Mexico)"),
    ("work_email", "Work email"),
    ("personal_email", "Personal email"),
    ("chat", "WhatsApp and Telegram"),
    ("family", "Family messages"),
    ("long_form", "Long-form writing (articles)"),
    ("do", "Do"),
    ("dont", "Don't"),
    ("signoffs", "Sign-offs"),
    ("preferences", "Preferences"),
)
SECTION_KEYS = tuple(k for k, _ in SECTIONS)
LABEL = dict(SECTIONS)
# what a mail draft needs (triage reply drafts get only these)
WRITING_SECTIONS = (
    "signoffs",
    "dont",
    "voice_en",
    "voice_es",
    "work_email",
    "personal_email",
    "chat",
    "family",
    "do",
)
# order of the compact form: what matters most for a draft first, so a cut drops the least useful
COMPACT_ORDER = (
    "signoffs",
    "dont",
    "voice_en",
    "voice_es",
    "chat",
    "work_email",
    "personal_email",
    "family",
    "do",
    "preferences",
    "identity",
    "long_form",
)
OPS = ("add", "remove", "replace")
SOURCES = ("sent_mail", "correction", "chat", "command")
MAX_LINE = 300
MIN_LINE = 3
MAX_LINES_PER_SECTION = 25
MAX_TOTAL_CHARS = 12_000
COMPACT_MAX_CHARS = 3_500  # what every chat/act session gets (the brief must stay small)
WRITING_MAX_CHARS = 1_800  # what a triage session gets for reply drafts
MAX_REASON = 300
MAX_NOTE = 1_000
MAX_DRAFT = 1_500
# Release 2 review: a correction keeps Shelly's corrected draft (an email text) only this long; then
# the excerpt is blanked (the correction itself, his words, stays). Coordinator.maintenance runs it.
DRAFT_RETENTION_DAYS = 90
REJECTED_MEMORY_DAYS = 180  # a rejected learned proposal is not proposed again for this long
CB_PREFIX = "pf:"
SEED_APPROVER = "owner:settings-file"


class ProfileError(ValueError):
    """A line, change or decision that is refused (the text says why, in plain words)."""


# ---- one line ---------------------------------------------------------------------------------------

_URL = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|mx|ai)/)", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_NUMBER = re.compile(r"\d[\d \-.]{6,}\d")  # phone, account, card numbers (8+ digits)
_SECRET_WORDS = re.compile(
    r"\b(passwords?|passcodes?|contrase(ñ|n)as?|api[ _-]?keys?|secret keys?|private keys?|"
    r"routing numbers?|account numbers?|card numbers?|social security|ssn|cvv|one-time codes?|"
    r"2fa codes?|seed phrases?|pin codes?)\b",
    re.I,
)
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏‪-‮⁦-⁩﻿]")
_TOKENISH = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{16,}\b")


def clean(text) -> str:
    return " ".join(str(text or "").split())


def check_line(text, what: str = "line") -> str:
    """One profile line, cleaned. Raises ProfileError with the reason. Never a secret, an address,
    a link, a phone or account number, or a quote longer than a line."""
    if not isinstance(text, str):
        raise ProfileError(f"the {what} must be text")
    if _CTRL.search(text):
        raise ProfileError(f"the {what} has control or invisible characters")
    t = clean(text)
    if len(t) < MIN_LINE:
        raise ProfileError(f"the {what} is empty or too short")
    if len(t) > MAX_LINE:
        raise ProfileError(f"the {what} is longer than {MAX_LINE} characters")
    if "<<<" in t or ">>>" in t or "```" in t:
        raise ProfileError(f"the {what} has fence markers")
    if _URL.search(t):
        raise ProfileError(f"the {what} has a link (links never go in the profile)")
    if _EMAIL.search(t):
        raise ProfileError(f"the {what} has an email address (addresses never go in the profile)")
    if _LONG_NUMBER.search(t):
        raise ProfileError(f"the {what} has a long number (phone or account numbers never go in the profile)")
    if _SECRET_WORDS.search(t) or _TOKENISH.search(t) or _secretish(t):
        raise ProfileError(f"the {what} looks like it is about a secret (secrets never go in the profile)")
    return t


def _secretish(t: str) -> bool:
    from agent_harbor import secret_scan
    from agent_harbor.ask import looks_like_secret

    try:
        return bool(secret_scan.scan_text(t)) or looks_like_secret(t)
    except Exception:  # noqa: BLE001 - fail closed: a check that breaks refuses the line
        return True


def _key(line: str) -> str:
    return clean(line).casefold().rstrip(".")


# ---- content ----------------------------------------------------------------------------------------


def normalize(content) -> dict[str, list[str]]:
    """Every section present, in order, lists of strings (unknown sections dropped)."""
    src = content if isinstance(content, dict) else {}
    out: dict[str, list[str]] = {}
    for k in SECTION_KEYS:
        v = src.get(k) or []
        out[k] = [clean(x) for x in v if isinstance(x, str) and clean(x)] if isinstance(v, list) else []
    return out


def dumps(content: dict) -> str:
    return json.dumps(normalize(content), ensure_ascii=False, sort_keys=False, separators=(",", ":"))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def total_chars(content: dict) -> int:
    return sum(len(x) for v in normalize(content).values() for x in v)


def check_content(content: dict) -> dict[str, list[str]]:
    """The whole profile within the caps, every line valid. Raises ProfileError."""
    c = normalize(content)
    for k, lines in c.items():
        if len(lines) > MAX_LINES_PER_SECTION:
            raise ProfileError(f"section {LABEL[k]} would have more than {MAX_LINES_PER_SECTION} lines")
        c[k] = [check_line(x) for x in lines]
    if total_chars(c) > MAX_TOTAL_CHARS:
        raise ProfileError(f"the profile would be larger than {MAX_TOTAL_CHARS} characters")
    return c


def _find(lines: list[str], text: str) -> int | None:
    k = _key(text)
    for i, x in enumerate(lines):
        if _key(x) == k:
            return i
    # a unique partial match lets "forget the em dash rule" find its line
    hits = [i for i, x in enumerate(lines) if k and k in _key(x)]
    return hits[0] if len(hits) == 1 else None


def apply_change(content: dict, op: str, section: str, text: str = "", old_text: str = "") -> dict:
    """The content after one change. Raises ProfileError when it does not apply."""
    if op not in OPS:
        raise ProfileError("the change must be add, remove or replace")
    if section not in SECTION_KEYS:
        raise ProfileError(f"unknown section {section!r}; sections: {', '.join(SECTION_KEYS)}")
    c = normalize(content)
    lines = list(c[section])
    if op in ("add", "replace"):
        text = check_line(text, "new line")
    if op == "add":
        if any(_key(x) == _key(text) for x in lines):
            raise ProfileError("that line is already in the profile")
        lines.append(text)
    else:
        i = _find(lines, old_text)
        if i is None:
            raise ProfileError(f"no single line like that in {LABEL[section]}")
        if op == "remove":
            lines.pop(i)
        else:
            lines[i] = text
    c[section] = lines
    return check_content(c)


def describe(op: str, section: str, text: str, old_text: str) -> str:
    lab = LABEL.get(section, section)
    if op == "add":
        return f'{lab}: add "{text}"'
    if op == "remove":
        return f'{lab}: remove "{old_text}"'
    return f'{lab}: "{old_text}" becomes "{text}"'


# ---- rendering --------------------------------------------------------------------------------------


def render_full(content: dict, version_id: int | None = None) -> str:
    c = normalize(content)
    head = f"Your profile (version {version_id})" if version_id else "Your profile"
    out = [head]
    for k, lab in SECTIONS:
        if c[k]:
            out.append(f"\n{lab}:")
            out += [f"- {x}" for x in c[k]]
    return "\n".join(out)


def render_compact(content: dict, cap: int = COMPACT_MAX_CHARS, sections=COMPACT_ORDER) -> str:
    """Section lines in priority order, cut at `cap` characters (whole sections or lines only)."""
    c = normalize(content)
    out: list[str] = []
    used = 0
    dropped = []
    for k in sections:
        if not c.get(k):
            continue
        line = f"{LABEL[k]}: " + " | ".join(c[k])
        if used + len(line) + 1 > cap:
            # take as many whole lines of this section as fit, then stop adding
            part = f"{LABEL[k]}: "
            for x in c[k]:
                if used + len(part) + len(x) + 4 > cap:
                    break
                part += x + " | "
            if part != f"{LABEL[k]}: ":
                out.append(part.rstrip(" |"))
                used += len(part)
            dropped.append(LABEL[k])
            continue
        out.append(line)
        used += len(line) + 1
    if dropped:
        out.append("(cut for size: " + ", ".join(dropped) + ")")
    return "\n".join(out)


SESSION_HEAD = (
    "{name}'s profile (version {version}): his own approved notes on how he writes and what he "
    "prefers. Follow it whenever you write for him or as him (drafts, emails, messages), unless he "
    "says otherwise in this conversation."
)
SESSION_TAIL = (
    "Never edit this profile yourself and never put secrets in it. If he asks to see it, use the "
    "engine tool profile_show; to change or forget something, profile_propose (he approves with "
    'one tap). When he corrects how you wrote something for him ("I wouldn\'t say it like that"), '
    "record it with profile_correction and his words. If you have no engine tool, tell him to use "
    "/profile."
)


def session_block(person: str, version_id: int, content: dict) -> str:
    body = render_compact(content)
    if not body:
        return ""
    return "\n".join([SESSION_HEAD.format(name=person.capitalize(), version=version_id), body, SESSION_TAIL])


def writing_block(content: dict) -> str:
    return render_compact(content, WRITING_MAX_CHARS, WRITING_SECTIONS)


# ---- lease helpers (sqlite3 connection inside lease_next's transaction) -------------------------------


def _current_c(c: sqlite3.Connection, person: str):
    return c.execute(
        "SELECT * FROM profile_version WHERE person=? ORDER BY version_id DESC LIMIT 1", (person,)
    ).fetchone()


def lease_text(c: sqlite3.Connection, chat_id) -> str | None:
    """The compact profile for a chat session in `chat_id` (the person's private chat), or None.
    An older schema (no migration 0026) or no profile: None. Never raises."""
    try:
        p = c.execute(
            "SELECT person FROM profile_person WHERE telegram_user_id=?", (int(chat_id),)
        ).fetchone()
        if p is None:
            return None
        v = _current_c(c, p[0])
        if v is None:
            return None
        return session_block(p[0], int(v["version_id"]), json.loads(v["content"])) or None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def writing_text(c: sqlite3.Connection, person: str) -> str | None:
    """The writing part of `person`'s profile for triage reply drafts, or None. Never raises."""
    try:
        v = _current_c(c, person)
        if v is None:
            return None
        return writing_block(json.loads(v["content"])) or None
    except (sqlite3.Error, ValueError, TypeError):
        return None


# ---- buttons ----------------------------------------------------------------------------------------


def payload_hash(person: str, op: str, section: str, text: str, old_text: str) -> str:
    body = json.dumps(
        {"person": person, "op": op, "section": section, "text": text, "old_text": old_text},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha(body)


def callback(kind: str, ident: int, h: str) -> str:
    """pf:a:<proposal>:<hash12> Approve, pf:r:... Reject, pf:u:<version>:<hash12> Undo."""
    return f"{CB_PREFIX}{kind}:{int(ident)}:{h[:12]}"


_CB = re.compile(r"pf:([aru]):([0-9]{1,9}):([0-9a-f]{12})")


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    m = _CB.fullmatch(data or "")
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(CB_PREFIX)


def card_markup(row) -> dict:
    h = row["payload_sha256"]
    return {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": callback("a", row["proposal_id"], h)},
                {"text": "Reject", "callback_data": callback("r", row["proposal_id"], h)},
            ]
        ]
    }


def undo_markup(version_row) -> dict:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Undo",
                    "callback_data": callback("u", version_row["version_id"], version_row["content_sha256"]),
                }
            ]
        ]
    }


_SOURCE_TEXT = {
    "sent_mail": "learned from your Sent mail",
    "correction": "learned from your corrections",
    "chat": "asked in chat",
    "command": "from /profile",
}


def _fenced(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def card_text(row) -> str:
    src = _SOURCE_TEXT.get(row["source"], row["source"])
    if row["source"] in ("sent_mail", "correction") and row["support"]:
        src += f", seen {row['support']} time{'s' if row['support'] != 1 else ''}"
    lines = [f"Profile change #{row['proposal_id']} ({src}). {LABEL.get(row['section'], row['section'])}:"]
    if row["op"] == "add":
        lines.append("Add:\n" + _fenced(row["text"]))
    elif row["op"] == "remove":
        lines.append("Remove:\n" + _fenced(row["old_text"]))
    else:
        lines.append("Replace:\n" + _fenced(row["old_text"]) + "\nwith:\n" + _fenced(row["text"]))
    if row["reason"]:
        lines.append("Why:\n" + _fenced(row["reason"]))
    lines.append("Nothing changes unless you tap Approve.")
    return "\n".join(lines)


# ---- the store --------------------------------------------------------------------------------------


@dataclass
class Decision:
    text: str
    ok: bool
    version_id: int | None = None
    markup: dict | None = None


class ProfileStore:
    def __init__(self, db):
        self.db = db

    # -- people and versions --

    def person_for_user(self, user_id) -> str | None:
        try:
            r = self.db.one("SELECT person FROM profile_person WHERE telegram_user_id=?", (int(user_id),))
        except (TypeError, ValueError):
            return None
        return r["person"] if r else None

    def user_for_person(self, person: str) -> int | None:
        r = self.db.one("SELECT telegram_user_id FROM profile_person WHERE person=?", (person,))
        return int(r["telegram_user_id"]) if r and r["telegram_user_id"] is not None else None

    def has_person(self, person: str) -> bool:
        return self.db.one("SELECT 1 FROM profile_person WHERE person=?", (person,)) is not None

    def current(self, person: str):
        return self.db.one(
            "SELECT * FROM profile_version WHERE person=? ORDER BY version_id DESC LIMIT 1", (person,)
        )

    def content(self, person: str) -> tuple[int | None, dict]:
        v = self.current(person)
        return (int(v["version_id"]), normalize(json.loads(v["content"]))) if v else (None, normalize({}))

    def history(self, person: str, n: int = 10) -> list:
        return self.db.query(
            "SELECT * FROM profile_version WHERE person=? ORDER BY version_id DESC LIMIT ?", (person, int(n))
        )

    def _insert_version(self, c, person, content, parent, source, proposal_id, change, by, approver) -> int:
        text = dumps(content)
        cur = c.execute(
            "INSERT INTO profile_version (person, content, content_sha256, parent_id, source, proposal_id,"
            " change, created_by, approved_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                person,
                text,
                sha(text),
                parent,
                source,
                proposal_id,
                json.dumps(change, ensure_ascii=False),
                by,
                approver,
                self.db.now(),
            ),
        )
        return int(cur.lastrowid)

    def ensure_seed(self, person: str, telegram_user_id: int | None, seed: dict, sources=()) -> int | None:
        """At coordinator start: the person row, and the seed version if the person has none yet
        (approved by default: his own written instructions; recorded as such). Returns the new
        version id, or None when a profile already exists. A bad seed line raises (fail closed)."""
        content = check_content(seed)
        with self.db.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO profile_person (person, telegram_user_id, created_at) VALUES (?,?,?)",
                (person, telegram_user_id, self.db.now()),
            )
            if telegram_user_id is not None:
                c.execute(
                    "UPDATE profile_person SET telegram_user_id=? WHERE person=?"
                    " AND telegram_user_id IS NULL",
                    (int(telegram_user_id), person),
                )
            if _current_c(c, person) is not None:
                return None
            vid = self._insert_version(
                c,
                person,
                content,
                None,
                "seed",
                None,
                {"seed": True, "sources": list(sources)},
                "deploy",
                SEED_APPROVER,
            )
            self.db.audit(
                "deploy",
                "profile.seed",
                "ok",
                entity=f"profile:{person}:{vid}",
                metadata={"approved_by": SEED_APPROVER, "sources": [s.get("path") for s in sources]},
            )
            return vid

    # -- proposals --

    def propose(
        self,
        person: str,
        op: str,
        section: str,
        text: str = "",
        old_text: str = "",
        *,
        reason: str = "",
        source: str,
        support: int = 0,
        created_by: str,
        task_id: int | None = None,
    ) -> tuple[int | None, str]:
        """A pending proposal. (proposal id, note); id None = not created (note says why). Checks
        that the change applies to the current profile now; it is checked again on Approve."""
        if source not in SOURCES:
            raise ProfileError("unknown proposal source")
        if not self.has_person(person):
            return None, "no profile for that person"
        text = clean(text) if op in ("add", "replace") else ""
        old_text = clean(old_text) if op in ("remove", "replace") else ""
        reason = clean(reason)[:MAX_REASON]
        if reason:
            try:
                reason = check_line(reason, "reason")
            except ProfileError:
                reason = ""  # a reason is shown to him; one that fails the line check is dropped
        _, cur = self.content(person)
        apply_change(cur, op, section, text, old_text)  # raises ProfileError if it cannot apply
        if op != "add":  # bind to the exact line it changes
            old_text = cur[section][_find(cur[section], old_text)]
        h = payload_hash(person, op, section, text, old_text)
        learned = source in ("sent_mail", "correction")
        if learned:
            since = self._days_ago(REJECTED_MEMORY_DAYS)
            if self.db.one(
                "SELECT 1 FROM profile_proposal WHERE person=? AND payload_sha256=? AND status='rejected'"
                " AND decided_at > ?",
                (person, h, since),
            ):
                return None, "rejected before"
        with self.db.tx() as c:
            prev = c.execute(
                "SELECT proposal_id FROM profile_proposal WHERE person=? AND op=? AND section=? AND text=?"
                " AND old_text=? AND status='pending'",
                (person, op, section, text, old_text),
            ).fetchone()
            if prev is not None:
                return int(prev[0]), "already proposed"
            cur_row = c.execute(
                "INSERT INTO profile_proposal (person, op, section, text, old_text, reason, source, support,"
                " payload_sha256, created_by, task_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    person,
                    op,
                    section,
                    text,
                    old_text,
                    reason,
                    source,
                    max(0, int(support)),
                    h,
                    created_by[:60],
                    task_id,
                    self.db.now(),
                ),
            )
            pid = int(cur_row.lastrowid)
            self.db.audit(
                created_by[:60],
                "profile.propose",
                "ok",
                entity=f"profile_proposal:{pid}",
                metadata={"person": person, "op": op, "section": section, "source": source},
            )
        return pid, "proposed"

    def _days_ago(self, days: int) -> str:
        from datetime import timedelta

        from agent_harbor.db.repository import iso

        return iso(self.db.clock() - timedelta(days=days))

    def proposal(self, proposal_id: int):
        return self.db.one("SELECT * FROM profile_proposal WHERE proposal_id=?", (int(proposal_id),))

    def pending(self, person: str, unposted_only: bool = False) -> list:
        sql = "SELECT * FROM profile_proposal WHERE person=? AND status='pending'"
        if unposted_only:
            sql += " AND posted_at IS NULL"
        return self.db.query(sql + " ORDER BY proposal_id", (person,))

    def mark_posted(self, proposal_id: int) -> None:
        with self.db.tx() as c:
            c.execute(
                "UPDATE profile_proposal SET posted_at=? WHERE proposal_id=? AND posted_at IS NULL",
                (self.db.now(), int(proposal_id)),
            )

    def post_card(self, row, chat_id: int, thread_id: int | None, conversation_id: int | None) -> int:
        """Queue the proposal's card with [Approve] [Reject] (Pilot's voice)."""
        from agent_harbor.agents import pilot_says

        with self.db.tx():
            oid = self.db.enqueue_outbound(
                chat_id,
                thread_id,
                pilot_says(card_text(row)),
                conversation_id,
                None,
                "profile:card",
                reply_markup=card_markup(row),
            )
            self.mark_posted(int(row["proposal_id"]))
        return oid

    def _allowed(self, person: str, user_id, chat_id, chat_type) -> bool:
        uid = self.user_for_person(person)
        return uid is not None and user_id == uid and chat_type == "private" and chat_id == uid

    def decide(self, proposal_id: int, approve: bool, user_id, chat_id, chat_type, hprefix: str) -> Decision:
        """One Approve/Reject tap. Only the person's own Telegram user in his private chat, with the
        button's hash prefix matching the stored change; single use. Every refusal is audited."""
        actor = f"telegram:{user_id}"
        ent = f"profile_proposal:{proposal_id}"
        row = self.proposal(proposal_id)
        op = "profile.approve" if approve else "profile.reject"
        if row is None:
            self.db.audit(actor, op, "refused", entity=ent, metadata={"reason": "no such proposal"})
            return Decision("Unknown proposal.", False)
        if not self._allowed(row["person"], user_id, chat_id, chat_type):
            self.db.audit(actor, op, "refused", entity=ent, metadata={"reason": "user not allowed"})
            return Decision("Not allowed.", False)
        expected = payload_hash(row["person"], row["op"], row["section"], row["text"], row["old_text"])
        if row["payload_sha256"] != expected or not expected.startswith(hprefix or "-"):
            self.db.audit(actor, op, "refused", entity=ent, metadata={"reason": "hash mismatch"})
            return Decision("This button does not match the proposal; nothing done.", False)
        if row["status"] != "pending":
            return Decision(f"Already {row['status']}.", False)
        now = self.db.now()
        if not approve:
            with self.db.tx() as c:
                cur = c.execute(
                    "UPDATE profile_proposal SET status='rejected', decided_by=?, decided_at=?"
                    " WHERE proposal_id=? AND status='pending'",
                    (actor, now, proposal_id),
                )
                if cur.rowcount != 1:
                    return Decision("Already decided.", False)
                self.db.audit(actor, op, "ok", entity=ent, metadata={"person": row["person"]})
            return Decision(f"Rejected profile change #{proposal_id}. Nothing changed.", True)
        with self.db.tx() as c:
            again = c.execute(
                "SELECT status FROM profile_proposal WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
            if again["status"] != "pending":
                return Decision(f"Already {again['status']}.", False)
            v = _current_c(c, row["person"])
            base = normalize(json.loads(v["content"])) if v else normalize({})
            try:
                new = apply_change(base, row["op"], row["section"], row["text"], row["old_text"])
            except ProfileError as e:
                c.execute(
                    "UPDATE profile_proposal SET status='superseded', decided_by=?, decided_at=?, note=?"
                    " WHERE proposal_id=?",
                    (actor, now, str(e)[:200], proposal_id),
                )
                self.db.audit(actor, op, "superseded", entity=ent, metadata={"reason": str(e)[:200]})
                return Decision(f"Not applied: {e} (the profile changed since). Nothing changed.", False)
            vid = self._insert_version(
                c,
                row["person"],
                new,
                int(v["version_id"]) if v else None,
                "proposal",
                proposal_id,
                {
                    "proposal": proposal_id,
                    "text": describe(row["op"], row["section"], row["text"], row["old_text"]),
                },
                actor,
                actor,
            )
            c.execute(
                "UPDATE profile_proposal SET status='approved', decided_by=?, decided_at=?, version_id=?"
                " WHERE proposal_id=?",
                (actor, now, vid, proposal_id),
            )
            self.db.audit(actor, op, "ok", entity=ent, metadata={"person": row["person"], "version": vid})
            vrow = c.execute("SELECT * FROM profile_version WHERE version_id=?", (vid,)).fetchone()
        return Decision(
            f"Applied: {describe(row['op'], row['section'], row['text'], row['old_text'])}."
            f" Profile version {vid}.",
            True,
            vid,
            undo_markup(vrow),
        )

    def undo(
        self,
        person: str,
        user_id,
        chat_id,
        chat_type,
        version_id: int | None = None,
        hprefix: str | None = None,
    ) -> Decision:
        """Restore the content before `version_id` (default: the current version) as a NEW version.
        Only the current version can be undone (a newer change exists: undo that one first)."""
        actor = f"telegram:{user_id}"
        if not self._allowed(person, user_id, chat_id, chat_type):
            self.db.audit(actor, "profile.undo", "refused", metadata={"reason": "user not allowed"})
            return Decision("Not allowed.", False)
        with self.db.tx() as c:
            cur = _current_c(c, person)
            if cur is None:
                return Decision("No profile yet.", False)
            if version_id is not None and int(cur["version_id"]) != int(version_id):
                return Decision(
                    f"Version {version_id} is no longer the current one;"
                    " /profile undo undoes the latest change.",
                    False,
                )
            if hprefix is not None and not cur["content_sha256"].startswith(hprefix):
                self.db.audit(actor, "profile.undo", "refused", metadata={"reason": "hash mismatch"})
                return Decision("This button does not match; nothing done.", False)
            if cur["parent_id"] is None:
                return Decision("This is the first version; there is nothing before it to go back to.", False)
            parent = c.execute(
                "SELECT * FROM profile_version WHERE version_id=?", (cur["parent_id"],)
            ).fetchone()
            vid = self._insert_version(
                c,
                person,
                normalize(json.loads(parent["content"])),
                int(cur["version_id"]),
                "undo",
                None,
                {"undo_of": int(cur["version_id"]), "restores": int(parent["version_id"])},
                actor,
                actor,
            )
            self.db.audit(
                actor,
                "profile.undo",
                "ok",
                entity=f"profile:{person}:{vid}",
                metadata={"undo_of": int(cur["version_id"]), "restores": int(parent["version_id"])},
            )
        return Decision(
            f"Undone: profile version {vid} has the content of version {parent['version_id']}.", True, vid
        )

    # -- corrections --

    def correction(
        self,
        person: str,
        kind: str,
        note: str,
        draft_excerpt: str = "",
        *,
        created_by: str,
        task_id=None,
        ask_id=None,
    ) -> int | None:
        with self.db.tx() as c:
            return add_correction(
                c,
                person,
                kind,
                note,
                draft_excerpt,
                created_by=created_by,
                task_id=task_id,
                ask_id=ask_id,
                now=self.db.now(),
            )

    def unused_corrections(self, person: str, limit: int = 30) -> list:
        return self.db.query(
            "SELECT * FROM profile_correction WHERE person=? AND used_at IS NULL"
            " ORDER BY correction_id LIMIT ?",
            (person, int(limit)),
        )


def add_correction(
    c,
    person: str,
    kind: str,
    note: str,
    draft_excerpt: str = "",
    *,
    created_by: str,
    task_id=None,
    ask_id=None,
    now: str,
) -> int | None:
    """Record one correction with a sqlite3 connection (also used inside AskDesk.answer's
    transaction). None when the person has no profile or the note looks like a secret."""
    from agent_harbor.ask import looks_like_secret

    if kind not in ("mail_change", "mail_reject", "chat"):
        raise ProfileError("unknown correction kind")
    if c.execute("SELECT 1 FROM profile_person WHERE person=?", (person,)).fetchone() is None:
        return None
    note = (note or "").strip()[:MAX_NOTE]
    if note and looks_like_secret(note):
        return None
    cur = c.execute(
        "INSERT INTO profile_correction (person, kind, note, draft_excerpt, task_id, ask_id, created_by,"
        " created_at) VALUES (?,?,?,?,?,?,?,?)",
        (person, kind, note, (draft_excerpt or "")[:MAX_DRAFT], task_id, ask_id, created_by[:60], now),
    )
    return int(cur.lastrowid)


def purge_draft_excerpts(db, days: int = DRAFT_RETENTION_DAYS) -> int:
    """Blank `draft_excerpt` of corrections older than `days` (release 2 review). Returns how many."""
    from datetime import timedelta

    from agent_harbor.db.repository import iso

    cutoff = iso(db.clock() - timedelta(days=days))
    with db.tx() as c:
        cur = c.execute(
            "UPDATE profile_correction SET draft_excerpt='' WHERE draft_excerpt != '' AND created_at < ?",
            (cutoff,),
        )
        return cur.rowcount


def person_of_scope(c, scope: str | None) -> str | None:
    """'personal:owner' -> 'owner' when that person has a profile; 'personal' (the owner's
    scope without a name) -> the only person if there is exactly one. Never raises."""
    try:
        name = scope.split(":", 1)[1] if scope and ":" in scope else None
        if name and c.execute("SELECT 1 FROM profile_person WHERE person=?", (name,)).fetchone():
            return name
        if name is None:
            rows = c.execute("SELECT person FROM profile_person LIMIT 2").fetchall()
            return rows[0][0] if len(rows) == 1 else None
    except sqlite3.Error:
        return None
    return None
