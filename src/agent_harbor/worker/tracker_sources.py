"""Tracker sources beyond the calendar, worker side (the design notes step 1; package
A10, task 0090). Mini worker only: the Mail store and the Drive folder are read here, by the
worker's pinned Python (Full Disk Access, no new TCC grant), each call in a child process with a
hard timeout (`connectors._subproc`). The coordinator side is `awareness/tracker_sources.py`.

Readers (registered with `engine_tracker.register_reader`; each returns a SourceRead of candidates
{source, external_id, title, start, end, data, sha}):

- `mail`: the Mail store reader's own scan (`mail_store.scan`, no cursor = the last 7 days of the
  allowlisted accounts' INBOX, as `harbor-mail recent` does), at most MAIL_BATCHES x MAIL_BATCH
  messages, 20 s per call, then matched in Python against the tracker's senders and subject
  words, newest first, at most `max_results`. Only Message-ID, subject, sender address and date
  leave this function: bodies never do. The read window is those 7 days, so older entries stay
  as they are (the tracker keeps what earlier daily runs found). A `window_days` over 7 (task
  0105 L1) reads with `mail_store.search` instead: the same senders and subject words
  (match "any"), newest first, at most `max_results`, headers only, 30 s, for the person and
  scope of the lease; the read window is then those days.
- `drive`: `DriveFolder.list_dir` of each named folder (10 s each, metadata only: no file is
  opened, no subfolder is listed, no search).
- `web`: the coordinator's rows for the listed web jobs (`engine.source_data.web` in the lease);
  no fetch. Only the jobs the tracker names are turned into candidates.

A reader that cannot read this time (timeout, store busy or changed, allowlist not set up, a
folder gone, no web data) raises SourceSkipped: the refresh skips that source with a note (in
the tracker's history), and its entries stay exactly as they are (nothing removed, no state
moved). Mail, Drive and web text is T3: it is fenced in every prompt (engine_tracker) and marks
the note T3; `data.trust` says so on each candidate.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta

from agent_harbor.awareness import access
from agent_harbor.connectors import drive_folder as D
from agent_harbor.connectors import mail_store as MS
from agent_harbor.connectors._subproc import ConnectorError
from agent_harbor.engine import probe_mail as P
from agent_harbor.worker import engine_tracker as ET

MAIL_BATCH = 200
MAIL_BATCHES = 5  # at most 1,000 messages of the last 7 days per refresh, 20 s per call
MAIL_WINDOW_S = MS.RESCAN_WINDOW_S
MAX_PER_FOLDER = 300
EPOCH = datetime(1970, 1, 2, tzinfo=UTC)


def _sha(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _iso(ts: float | int | None) -> str | None:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _cand(source: str, ext: str, title: str, start, where: str, sha: str, **extra) -> dict:
    return {
        "source": source,
        "external_id": ext[:400],
        "title": " ".join(str(title or "").split())[:300] or "(untitled)",
        "start": start,
        "end": start,
        "data": {
            "calendar": where[:100],  # where it came from: shown, and what hints match on
            "calendar_id": "",
            "all_day": False,
            "location": "",
            "invite": False,
            "weekly": False,
            "trust": "T3",
            **extra,
        },
        "sha": sha,
    }


# ---- mail ------------------------------------------------------------------------------------------


def mail_matches(m: MS.MailMessage, senders: list[str], subject_has: list[str]) -> bool:
    """A sender (address, "@domain" or a name word) OR a subject word. Accents and case ignored."""
    addr = (m.sender_address or "").strip().casefold()
    name = ET.TR.norm(m.sender_name)
    for s in senders:
        s = s.strip().casefold()
        if s.startswith("@"):
            if addr.endswith(s):
                return True
        elif "@" in s:
            if addr == s:
                return True
        elif ET.TR.norm(s) and (ET.TR.norm(s) in name or s in addr):
            return True
    subj = ET.TR.norm(m.subject)
    return any(ET.TR.norm(w) and ET.TR.norm(w) in subj for w in subject_has)


def _owner_check(eng: dict, name: str) -> None:
    """Review round 2 (finding 2): mail and Drive are read only for the accounts' owner in his own
    scope, and only when the coordinator's lease said so (`source_data[name]`, checked there too)."""
    if not access.owns_accounts(eng.get("person"), eng.get("scope")):
        raise ET.SourceSkipped(f"{name} is read only for the accounts' owner in his own scope")
    sd = (eng.get("source_data") or {}).get(name)
    if not isinstance(sd, dict) or sd.get("error") or not sd.get("ok"):
        why = sd.get("error") if isinstance(sd, dict) and sd.get("error") else "no permission in the lease"
        raise ET.SourceSkipped(f"{name}: {str(why)[:100]}")


def read_mail(eng: dict, scfg: dict, s, tick) -> ET.SourceRead:
    # review round 2 (finding 2): the person's own mail only. The allowlist (setup session) lists
    # the accounts' owner's personal Mail accounts, never the work account (access.ACCOUNTS_PERSON).
    _owner_check(eng, "mail")
    # task 0094 (A4b): the lease's verified settings (daemon `access.use`). A4b has no mail read
    # level (`access.mail.accounts` is not writable yet; the allowlist file below is the mail
    # access control); the mail tool turned off (`tools.mail.enabled` false) means not read here.
    if not access.current().tool_enabled("mail"):
        raise ET.SourceSkipped("mail is off (setting tools.mail.enabled)")
    enabled, accounts = P.read_allowlist(s.allowlist)
    if not enabled:
        raise ET.SourceSkipped("mail allowlist not set up")
    now = ET._now()
    senders, words = list(scfg.get("senders") or []), list(scfg.get("subject_has") or [])
    cap = int(scfg.get("max_results") or 100)
    days = int(scfg.get("window_days") or 0)
    if days * 86400 > MAIL_WINDOW_S:
        return _search_mail(eng, s, tick, sorted(accounts), now, days, senders, words, cap)
    out = ET.SourceRead(start=now - timedelta(seconds=MAIL_WINDOW_S), end=now + timedelta(days=1))
    msgs: list[MS.MailMessage] = []
    cursor = None
    try:
        for _ in range(MAIL_BATCHES):
            res = MS.scan(
                sorted(accounts),
                cursor,
                (),
                mail_root=s.mail_root,
                batch=MAIL_BATCH,
                timeout=MS.SCAN_TIMEOUT_S,
                now=now.timestamp(),
            )
            out.chunks += 1
            msgs.extend(res.messages)
            cursor = res.cursor
            if tick() is False:
                raise ET.LeaseLost("lease lost while reading mail")
            if not res.has_more:
                break
        else:
            out.complete = False  # more mail than one refresh reads: nothing may count as deleted
    except MS.MailStoreBusy:
        raise ET.SourceSkipped("Mail store busy") from None
    except MS.MailStoreError as e:
        raise ET.SourceSkipped(f"Mail store: {e.code}") from None
    except ConnectorError as e:  # ConnectorTimeout included: no answer within 20 s
        raise ET.SourceSkipped(f"Mail store did not answer ({e.code})") from None
    hits, seen = [], set()
    for m in sorted(msgs, key=lambda x: x.date_received or 0, reverse=True):
        if m.message_id in seen or not mail_matches(m, senders, words):
            continue
        seen.add(m.message_id)
        hits.append(m)
    if len(hits) > cap:
        out.complete = False
    _mail_candidates(out, hits[:cap])
    return out


def _search_mail(eng, s, tick, accounts, now, days, senders, words, cap) -> ET.SourceRead:
    """A window over 7 days: one bounded mail_store.search (task 0105 L1)."""
    out = ET.SourceRead(start=now - timedelta(days=days), end=now + timedelta(days=1))
    try:
        res = MS.search(
            eng["person"],
            eng["scope"],
            accounts,
            since=(now - timedelta(days=days)).timestamp(),
            senders=senders,
            subject_words=words,
            match="any",
            limit=cap,
            mail_root=s.mail_root,
            timeout=MS.SEARCH_TIMEOUT_S,
            now=now.timestamp(),
        )
    except MS.MailStoreBusy:
        raise ET.SourceSkipped("Mail store busy") from None
    except MS.MailStoreError as e:
        raise ET.SourceSkipped(f"Mail store: {e.code}") from None
    except ConnectorError as e:
        raise ET.SourceSkipped(f"Mail store did not answer ({e.code})") from None
    except ValueError as e:
        raise ET.SourceSkipped(f"mail search: {str(e)[:100]}") from None
    out.chunks += 1
    if tick() is False:
        raise ET.LeaseLost("lease lost while reading mail")
    if res.has_more:
        out.complete = False  # more hits than max_results, or the time budget: nothing counts as deleted
    seen: set[str] = set()
    hits = []
    for m in sorted(res.messages, key=lambda x: x.date_received or 0, reverse=True):
        if m.message_id not in seen:
            seen.add(m.message_id)
            hits.append(m)
    _mail_candidates(out, hits[:cap])
    return out


def _mail_candidates(out: ET.SourceRead, hits: list[MS.MailMessage]) -> None:
    for m in hits:
        when = _iso(m.date_received or m.date_sent)
        addr = (m.sender_address or "")[:254]
        out.candidates.append(
            _cand(
                "mail",
                m.message_id,
                m.subject,
                when,
                f"Mail: {addr}",
                _sha("mail", m.message_id, m.subject, addr, when),
            )
        )


# ---- drive -----------------------------------------------------------------------------------------


def _drive(s, account: str, eng: dict) -> D.DriveFolder:
    # only the person's own non-work accounts, from the one map (access.DRIVE_ACCOUNTS)
    acct = access.personal_accounts(eng.get("person"), eng.get("scope")).get(account)
    if acct is None:
        raise ET.SourceSkipped(f"drive account {account!r} is not read by trackers")
    cs = (getattr(s, "extra", None) or {}).get("cloudstorage") or os.environ.get("HARBOR_CLOUDSTORAGE")
    return D.DriveFolder(D.account_root(acct, cs) if cs else D.account_root(acct))


def read_drive(eng: dict, scfg: dict, s, tick) -> ET.SourceRead:
    account = str(scfg.get("account") or "personal")
    _owner_check(eng, "drive")
    # task 0094 (A4b): `access.drive.<account>` off (or the drive tool off) -> skipped with a
    # note before the folder is touched; `read` is enough (a listing is a read).
    view = access.current()
    if view.drive(account) == "off":
        raise ET.SourceSkipped(f"Drive {account} access is off (setting access.drive.{account})")
    if not view.tool_enabled(access.DRIVE_TOOL):
        raise ET.SourceSkipped("Drive is off (setting tools.drive.enabled)")
    drive = _drive(s, account, eng)
    out = ET.SourceRead(start=EPOCH, end=ET._now() + timedelta(days=1))
    for rel in scfg.get("paths") or []:
        try:  # exactly this folder: one listing, metadata only, 10 s
            ents = drive.list_dir(rel, timeout=D.LIST_TIMEOUT_S)
        except D.DriveUnavailable as e:
            raise ET.SourceSkipped(f"Drive did not answer ({str(e)[:80]})") from None
        except (D.DriveNotFound, D.DrivePathRefused) as e:
            raise ET.SourceSkipped(f"Drive folder {rel!r}: {e.code}") from None
        except ConnectorError as e:
            raise ET.SourceSkipped(f"Drive: {e.code}") from None
        out.chunks += 1
        if len(ents) > MAX_PER_FOLDER or len(ents) >= D.MAX_LIST_ENTRIES:
            out.complete = False
        for e in ents[:MAX_PER_FOLDER]:
            if e.name.startswith("."):
                continue  # hidden files and our own temp files
            when = _iso(e.mtime)
            out.candidates.append(
                _cand(
                    "drive",
                    f"{account}:{rel}/{e.name}",
                    e.name + ("/" if e.is_dir else ""),
                    when,
                    f"Drive: {rel}",
                    _sha("drive", rel, e.name, e.is_dir, e.size, int(e.mtime or 0)),
                )
            )
        if tick() is False:
            raise ET.LeaseLost("lease lost while listing Drive")
    return out


# ---- web -------------------------------------------------------------------------------------------


def read_web(eng: dict, scfg: dict, s, tick) -> ET.SourceRead:
    d = (eng.get("source_data") or {}).get("web")
    if not isinstance(d, dict):
        raise ET.SourceSkipped("no web results in the lease")
    if d.get("error"):  # review round 2 (finding 1): the coordinator's lease hook failed
        raise ET.SourceSkipped(f"web: {str(d['error'])[:100]}")
    want = {int(i) for i in scfg.get("job_ids") or [] if isinstance(i, int)}
    start = ET.C.parse_dt(d.get("since")) or EPOCH
    until = ET.C.parse_dt(d.get("until")) or ET._now()
    out = ET.SourceRead(start=start, end=until + timedelta(days=1))
    out.complete = not d.get("missing") and not d.get("truncated")
    for j in d.get("jobs") or []:
        jid = j.get("job_id")
        if jid not in want:  # by id only: never a job the tracker does not name
            continue
        where = f"Web: {j.get('title') or f'job {jid}'}"
        for r in j.get("checks") or []:
            title = r.get("summary") or r.get("title") or f"Page changed ({r.get('outcome')})"
            out.candidates.append(
                _cand(
                    "web",
                    f"job{jid}:run{r.get('run_id')}",
                    title,
                    r.get("at"),
                    where,
                    _sha("web", jid, r.get("run_id"), title, r.get("at")),
                )
            )
        for r in j.get("docs") or []:
            title = r.get("name") or str(r.get("url") or "").rsplit("/", 1)[-1] or "document"
            out.candidates.append(
                _cand(
                    "web",
                    f"job{jid}:doc:{str(r.get('sha256'))[:24]}",
                    title,
                    r.get("at"),
                    where,
                    _sha("web", jid, r.get("sha256"), title),
                )
            )
        out.chunks += 1
    return out


ET.register_reader("mail", read_mail)
ET.register_reader("drive", read_drive)
ET.register_reader("web", read_web)
