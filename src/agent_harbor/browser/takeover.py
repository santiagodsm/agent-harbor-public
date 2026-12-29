"""Browser takeover: grants and the Ask kind `takeover` (the design notes, 7.2,
7.4, 8; task 0110 B2).

Flow (CAPTCHA, login, 2FA, anything a human must do on the page):

1. Worker side. The page needs a human (detector: `needs_human`), so the model calls
   `browser_takeover(reason)` (tools/browser -> api.takeover -> `request` here). That reads where
   the page is (domain only), parks the browser host (host op `park`, until now + 20 min + 2 min,
   never past the host deadline) and writes the run's Ask file (HARBOR_ASK_FILE) with kind
   `takeover`, so the run parks even if the model keeps going (worker/ask_park.ParkWatch). The model
   does not call ask_owner (its "one question per run" check refuses a second one anyway).
2. Coordinator side. `AskDesk.park` hands kind `takeover` to `park` here: checks the site and
   reason, requires an open `browser_session` row of this task and scope (written by the host
   itself, so an Ask file written by other means cannot open a takeover), creates the takeover
   grant (browser_grant, mode takeover, raw token only in the button URL), records the Ask row with
   action {"grant_id", "site", "reason"} (the payload hash binds the card to that grant: a changed
   grant is a new card), parks the task and posts the card (takeover_card.py): [Take over]
   (web_app), [Skip], [Stop the task].
3. Answers. [Skip] (`ask:<id>:o0:<hash>`) and expiry RESUME the run (answer_choice `skipped` /
   `expired`), never fail it; [Stop the task] cancels it (grant `stopped`); [Hand back] in the viewer
   (B3) calls `hand_back` (answer_choice `handed_back`, single use). The resumed session gets the
   matching prompt (`resume_prompt`): look at the page with browser_read first; a takeover is never
   an approval, so a purchase step still asks (gates.py).

Grant API (B3 0111 builds the viewer and the /v1/browser/verify and /grant endpoints on these;
every function takes an open sqlite3 connection inside the caller's transaction, `now` an aware
datetime; times stored as repository.iso):

    create_grant(c, *, caller, scope, owner, person, task_id, mode, site, reason="", now,
                 ttl_s=None, ask_id=None, message_id=None, session_id=None) -> (grant_id, raw_token)
    lookup_grant(c, token, *, now, mode=None, scope=None) -> (row | None, reason)
        reason "" when usable; else "no such grant" | "closed" | "expired" | "wrong mode" |
        "wrong scope" | "task not parked" (takeover: its task must still be parked on its Ask)
    get_grant(c, grant_id) -> row | None
    mark_opened(c, grant_id, *, user_id, tailnet_login, now, not_after=None) -> bool
        first open only: opened_at, opened_by, tailnet_login; expires_at = now + 15 min (the
        session), capped by not_after (the browser deadline, epoch or datetime)
    extend(c, grant_id, *, now, not_after=None) -> bool     the one +15 min, after an open
    close_grant(c, grant_id, outcome, *, now) -> bool       single use (handed_back, expired,
        skipped, stopped, closed, refused); also drops the web_app button from the stored card
    hand_back(co, grant_id, *, user_id, state="") -> (note, ok)   the viewer's [Hand back]

The coordinator re-parks nothing: B3 calls the host's `op_park` (via viewer.attach) on open and
extend so the browser stays while he works.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import time
from datetime import UTC, datetime, timedelta

from agent_harbor.awareness._contract import Result
from agent_harbor.browser import takeover_card as card

log = logging.getLogger("agent_harbor.browser.takeover")

KIND = "takeover"
MODES = ("takeover", "watch")
OUTCOMES = ("handed_back", "expired", "skipped", "stopped", "closed", "refused")
REASONS = ("captcha", "login", "verify")
TAKEOVER_TTL_S = 20 * 60  # unanswered card (design 7.4)
SESSION_S = 15 * 60  # from the first open (design 7.2)
EXTEND_S = 15 * 60  # the one extension
WATCH_TTL_S = 15 * 60
PARK_GRACE_S = 120
MAX_STATE = 300
_SITE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def _iso(dt: datetime) -> str:
    from agent_harbor.db.repository import iso

    return iso(dt)


def _parse(s) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def clean_site(site) -> str | None:
    s = str(site or "").strip().lower().rstrip(".")
    return s if _SITE.match(s) else None


def token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


# ---- the grant API (B3 uses these) -----------------------------------------------------------------


def create_grant(
    c,
    *,
    caller: str,
    scope: str,
    owner: str,
    person: str,
    task_id: int,
    mode: str,
    site: str,
    reason: str = "",
    now: datetime,
    ttl_s: float | None = None,
    ask_id: int | None = None,
    message_id: int | None = None,
    session_id: int | None = None,
) -> tuple[int, str]:
    """A new grant row; returns (grant_id, raw token). The raw token is never stored."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if not person or not scope:
        raise ValueError("a grant needs person and scope")
    s = clean_site(site)
    if s is None:
        raise ValueError("site must be a domain")
    ttl = ttl_s if ttl_s is not None else (TAKEOVER_TTL_S if mode == "takeover" else WATCH_TTL_S)
    token = secrets.token_urlsafe(32)  # 32 random bytes
    cur = c.execute(
        "INSERT INTO browser_grant (caller, scope, owner, person, task_id, mode, token_hash, site, reason,"
        " ask_id, message_id, session_id, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            caller or "?",
            scope,
            owner or person,
            person,
            int(task_id),
            mode,
            token_hash(token),
            s,
            (reason or "")[:40],
            ask_id,
            message_id,
            session_id,
            _iso(now),
            _iso(now + timedelta(seconds=float(ttl))),
        ),
    )
    return int(cur.lastrowid), token


def get_grant(c, grant_id: int):
    return c.execute("SELECT * FROM browser_grant WHERE grant_id=?", (int(grant_id),)).fetchone()


def lookup_grant(c, token: str, *, now: datetime, mode: str | None = None, scope: str | None = None):
    """(row, "") for a usable grant, else (row or None, the refusal reason). Fails closed."""
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        return None, "no such grant"
    row = c.execute("SELECT * FROM browser_grant WHERE token_hash=?", (token_hash(token),)).fetchone()
    if row is None:
        return None, "no such grant"
    if row["closed_at"] is not None:
        return row, "closed"
    exp = _parse(row["expires_at"])
    if exp is None or now >= exp:
        return row, "expired"
    if mode is not None and row["mode"] != mode:
        return row, "wrong mode"
    if scope is not None and row["scope"] != scope:
        return row, "wrong scope"
    if row["mode"] == "takeover":
        a = c.execute(
            "SELECT a.status AS ask_status, t.status AS task_status FROM ask_request a"
            " JOIN task t ON t.task_id = a.task_id WHERE a.ask_id=? AND a.task_id=? AND a.kind='takeover'",
            (row["ask_id"], row["task_id"]),
        ).fetchone()
        from agent_harbor.ask import PARKED_STATUS

        if a is None or a["ask_status"] != "pending" or a["task_status"] != PARKED_STATUS:
            return row, "task not parked"
    return row, ""


def _cap(dt: datetime, not_after) -> datetime:
    if not_after is None:
        return dt
    if isinstance(not_after, int | float):
        not_after = datetime.fromtimestamp(float(not_after), UTC)
    return min(dt, not_after)


def mark_opened(
    c, grant_id: int, *, user_id: int, tailnet_login: str | None, now: datetime, not_after=None
) -> bool:
    exp = _cap(now + timedelta(seconds=SESSION_S), not_after)
    cur = c.execute(
        "UPDATE browser_grant SET opened_at=?, opened_by=?, tailnet_login=?, expires_at=?"
        " WHERE grant_id=? AND opened_at IS NULL AND closed_at IS NULL AND expires_at > ?",
        (_iso(now), int(user_id), (tailnet_login or "")[:200] or None, _iso(exp), int(grant_id), _iso(now)),
    )
    return cur.rowcount == 1


def extend(c, grant_id: int, *, now: datetime, not_after=None) -> bool:
    row = get_grant(c, grant_id)
    if row is None or row["opened_at"] is None or row["extended_at"] is not None or row["closed_at"]:
        return False
    exp = _parse(row["expires_at"])
    if exp is None or now >= exp:
        return False
    new = _cap(exp + timedelta(seconds=EXTEND_S), not_after)
    cur = c.execute(
        "UPDATE browser_grant SET extended_at=?, expires_at=? WHERE grant_id=? AND extended_at IS NULL"
        " AND closed_at IS NULL",
        (_iso(now), _iso(new), int(grant_id)),
    )
    return cur.rowcount == 1


def close_grant(c, grant_id: int, outcome: str, *, now: datetime) -> bool:
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}")
    cur = c.execute(
        "UPDATE browser_grant SET closed_at=?, outcome=? WHERE grant_id=? AND closed_at IS NULL",
        (_iso(now), outcome, int(grant_id)),
    )
    if cur.rowcount != 1:
        return False
    strip_viewer(c, grant_id)
    return True


def strip_viewer(c, grant_id: int) -> None:
    """Drop the web_app button (it carries the raw token) from a closed grant's stored card."""
    row = get_grant(c, grant_id)
    if row is not None and row["ask_id"] is not None:
        # the raw token leaves the stored card once the grant is closed
        o = c.execute(
            "SELECT o.id, o.reply_markup FROM ask_request a JOIN outbound_message o ON o.id = a.outbound_id"
            " WHERE a.ask_id=?",
            (row["ask_id"],),
        ).fetchone()
        if o is not None and o["reply_markup"]:
            c.execute(
                "UPDATE outbound_message SET reply_markup=? WHERE id=?",
                (card.without_viewer(o["reply_markup"]), o["id"]),
            )


def _grant_of(row) -> int | None:
    try:
        a = json.loads(row["action"] or "{}")
        g = a.get("grant_id")
        return int(g) if isinstance(g, int) and not isinstance(g, bool) else None
    except (ValueError, TypeError):
        return None


# ---- worker side: browser_takeover -------------------------------------------------------------------


def request(
    person: str, scope: str, *, task_id: int, reason: str, site: str, ask_file: str | None = None
) -> Result:
    """Write the run's Ask file with kind takeover (the run then parks). The host is already parked
    by api.takeover. The payload carries only the site (domain) and the reason; who asks and whose
    scope it is come from the worker (ask_park.collect), the grant from the coordinator."""
    path = ask_file if ask_file is not None else os.environ.get("HARBOR_ASK_FILE", "")
    data = {"site": site, "reason": reason}
    if not path:
        return Result(
            False,
            "A takeover needs a chat task (it parks the run until Owner is done); here it is not "
            "available. Stop and say in your reply that the page needs him on " + site + ".",
            data,
        )
    if os.path.exists(path):
        return Result(
            False, "You already asked in this run; only one question per run. End your turn now.", data
        )
    body = {
        "question": card.question(site, reason),
        "options": [card.SKIP],
        "allow_free_text": False,
        "kind": KIND,
        "why": None,
        "takeover": data,
    }
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(body, ensure_ascii=False).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return Result(
        True,
        f"Owner gets a card to take over on {site} ({card.REASON_TEXT.get(reason, reason)}). The task is "
        "now parked: end your turn immediately with one short line. Do not call ask_owner and do not "
        "touch the browser. You are resumed in this session when he hands back, skips, or after 20 "
        "minutes; then read the page with browser_read before going on.",
        data,
    )


def park_until(now: float | None = None) -> float:
    return (time.time() if now is None else now) + TAKEOVER_TTL_S + PARK_GRACE_S


# ---- coordinator side ------------------------------------------------------------------------------


def park(desk, agent_id: str, info: dict, report: dict, a) -> bool:
    """AskDesk.park for kind takeover (the caller checked: a chat task, a readable AskIn)."""
    from agent_harbor import ask
    from agent_harbor.coordinator.service import agent_label

    db = desk.db
    task_id = int(info["task_id"])
    t = db.task(task_id)
    tk = a.takeover if isinstance(a.takeover, dict) else {}
    site, reason = clean_site(tk.get("site")), tk.get("reason")
    scope = (a.scope or "personal")[:100]
    caller = (a.caller or agent_id)[:60]
    if site is None or reason not in REASONS:
        desk._refuse(
            task_id, agent_id, "a takeover needs the site (a domain) and a reason (captcha, login, verify)"
        )
        return False
    sess = db.one(
        "SELECT * FROM browser_session WHERE task_id=? AND closed_at IS NULL"
        " ORDER BY session_id DESC LIMIT 1",
        (task_id,),
    )
    if sess is None or sess["scope"] != scope or bool(sess["throwaway"]):
        desk._refuse(task_id, agent_id, "a takeover needs this task's own open browser (none is running)")
        return False
    person = sess["person"]
    base = card.viewer_base()  # plain reads (env, browser-ports.json); never a process
    now_dt = db.clock()
    conv = db.conversation(t["conversation_id"])
    question = card.question(site, reason)
    options = [card.SKIP]
    session = a.session_id or report.get("session_id")
    label = agent_label(agent_id)
    with db.tx() as c:
        c.execute(
            "UPDATE ask_request SET status='cancelled' WHERE task_id=? AND status IN ('pending','answered')",
            (task_id,),
        )
        # an earlier open takeover grant of this task is superseded
        for g in c.execute(
            "SELECT grant_id FROM browser_grant WHERE task_id=? AND mode='takeover' AND closed_at IS NULL",
            (task_id,),
        ).fetchall():
            close_grant(c, g["grant_id"], "closed", now=now_dt)
        grant_id, token = create_grant(
            c,
            caller=caller,
            scope=scope,
            owner=sess["owner"] or person,
            person=person,
            task_id=task_id,
            mode="takeover",
            site=site,
            reason=reason,
            now=now_dt,
            session_id=sess["session_id"],
        )
        g = get_grant(c, grant_id)
        action = {"grant_id": grant_id, "site": site, "reason": reason}
        phash = ask.payload_hash(task_id, KIND, question, options, False, action)
        cur = c.execute(
            "INSERT INTO ask_request (task_id, execution_id, conversation_id, agent_id, caller, scope, kind,"
            " question, options, free_text, why, action, payload_hash, action_hash, session_id, status,"
            " created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,0,NULL,?,?,NULL,?,'pending',?,?)",
            (
                task_id,
                info.get("execution_id"),
                t["conversation_id"],
                agent_id,
                caller,
                scope,
                KIND,
                question,
                json.dumps(options),
                ask._canon(action),
                phash,
                session,
                _iso(now_dt),
                g["expires_at"],
            ),
        )
        ask_id = int(cur.lastrowid)
        c.execute("UPDATE browser_grant SET ask_id=? WHERE grant_id=?", (ask_id, grant_id))
        c.execute(
            "UPDATE task SET status=?, updated_at=? WHERE task_id=?",
            (ask.PARKED_STATUS, _iso(now_dt), task_id),
        )
        url = card.viewer_url(base, token)
        chat_id, thread = conv["chat_id"], conv["message_thread_id"] or None
        if int(chat_id) < 0:
            # a group chat cannot carry web_app buttons (design 7.2): the requester's private chat
            chat_id, thread = min(ask.answerers(desk.cfg, scope)), None
        oid = db.enqueue_outbound(
            chat_id,
            thread,
            desk._pilot(card.text(label, site, reason, has_button=url is not None)),
            conv["conversation_id"],
            task_id,
            ask.OUT_KIND,
            reply_markup=card.buttons(ask_id, phash, url),
        )
        c.execute("UPDATE ask_request SET outbound_id=? WHERE ask_id=?", (oid, ask_id))
        db.audit(
            agent_id,
            "ask.create",
            "ok",
            entity=f"ask:{ask_id}",
            metadata={"task": task_id, "kind": KIND, "hash": phash[:16], "session": bool(session)},
        )
        db.audit(
            agent_id,
            "browser.grant",
            "ok",
            entity=f"grant:{grant_id}",
            metadata={
                "task": task_id,
                "mode": "takeover",
                "site": site,
                "reason": reason,
                "button": bool(url),
            },
        )
    return True


def _requeue(desk, c, row, choice: str, answer: str, actor: str) -> bool:
    now = desk.db.now()
    cur = c.execute(
        "UPDATE ask_request SET status='answered', answer=?, answer_choice=?, answered_by=?, answered_at=?"
        " WHERE ask_id=? AND status='pending'",
        (answer, choice, actor, now, row["ask_id"]),
    )
    if cur.rowcount != 1:
        return False
    from agent_harbor.ask import PARKED_STATUS

    t = c.execute("SELECT status FROM task WHERE task_id=?", (row["task_id"],)).fetchone()
    if t is not None and t["status"] == PARKED_STATUS:
        c.execute(
            "UPDATE task SET status='queued', target_agent=?, needs_attention=0, attention_reason=NULL,"
            " updated_at=? WHERE task_id=?",
            (row["agent_id"], now, row["task_id"]),
        )
    return True


def _site(row) -> str:
    try:
        return str(json.loads(row["action"] or "{}").get("site") or "the site")
    except ValueError:
        return "the site"


def answer_skip(desk, c, row, actor: str) -> tuple[str, bool]:
    """[Skip]: the run resumes without the site (never fails)."""
    from agent_harbor.coordinator.service import agent_label

    if not _requeue(desk, c, row, "skipped", "skipped", actor):
        return "Already answered.", False
    g = _grant_of(row)
    if g is not None:
        close_grant(c, g, "skipped", now=desk.db.clock())
    desk.db.audit(
        actor,
        "ask.answer",
        "ok",
        entity=f"ask:{row['ask_id']}",
        metadata={"task": row["task_id"], "choice": "skipped"},
    )
    who = agent_label(row["agent_id"])
    desk.co.reply_in_task_topic(row["task_id"], f"Skipped. {who} goes on without {_site(row)}.")
    return f"Skipped; {who} goes on.", True


def on_stop(desk, c, row) -> None:
    g = _grant_of(row)
    if g is not None:
        close_grant(c, g, "stopped", now=desk.db.clock())


def expire(desk, c, row) -> None:
    """The card's time is up. If he opened the viewer and the session is still live, the Ask waits
    for the session's end; otherwise the grant expires and the run RESUMES (never fails)."""
    from agent_harbor.coordinator.service import agent_label

    now_dt = desk.db.clock()
    gid = _grant_of(row)
    g = get_grant(c, gid) if gid is not None else None
    if g is not None and g["closed_at"] is None and g["opened_at"] is not None:
        exp = _parse(g["expires_at"])
        if exp is not None and exp > now_dt:
            c.execute("UPDATE ask_request SET expires_at=? WHERE ask_id=? AND status='pending'",
                      (g["expires_at"], row["ask_id"]))  # fmt: skip
            return
    if not _requeue(desk, c, row, "expired", "expired", "coordinator"):
        return
    if gid is not None:
        close_grant(c, gid, "expired", now=now_dt)
    desk.db.audit(
        "coordinator",
        "ask.expire",
        "ok",
        entity=f"ask:{row['ask_id']}",
        metadata={"kind": KIND, "resumed": True},
    )
    desk.co.reply_in_task_topic(
        row["task_id"],
        f"The takeover on {_site(row)} expired without an answer. {agent_label(row['agent_id'])} goes on "
        "without it and tells you what it could not finish.",
    )


def hand_back(
    co, grant_id: int, *, user_id: int, state: str = "", viewer_closed: bool = False
) -> tuple[str, bool]:
    """The viewer's [Hand back] (B3 calls this after its own session checks): answers the takeover
    Ask with `handed_back` plus a one-line state, closes the grant (single use: a second tap does
    nothing) and re-queues the task for the worker that holds the session."""
    from agent_harbor import ask
    from agent_harbor.coordinator.service import agent_label

    db = co.db
    actor = f"telegram:{user_id}"
    with db.tx() as c:
        g = get_grant(c, grant_id)
        if g is None or g["mode"] != "takeover" or g["ask_id"] is None:
            db.audit(actor, "browser.hand_back", "rejected", entity=f"grant:{grant_id}",
                     metadata={"reason": "no such takeover"})  # fmt: skip
            return "No such takeover.", False
        row = c.execute("SELECT * FROM ask_request WHERE ask_id=?", (g["ask_id"],)).fetchone()
        if row is None or row["kind"] != KIND or row["task_id"] != g["task_id"]:
            return "No such takeover.", False
        if user_id not in ask.answerers(co.cfg, row["scope"]) or row["scope"] != g["scope"]:
            db.audit(actor, "browser.hand_back", "rejected", entity=f"grant:{grant_id}",
                     metadata={"reason": "user not allowed"})  # fmt: skip
            return "Not allowed.", False
        # viewer_closed: B3's /v1/browser/verify closed it single use (outcome handed_back) just
        # before calling this through HAND_BACK_HOOKS; the Ask is still pending
        closed_here = viewer_closed and g["outcome"] == "handed_back"
        if (g["closed_at"] is not None and not closed_here) or row["status"] != "pending":
            db.audit(actor, "browser.hand_back", "rejected", entity=f"grant:{grant_id}",
                     metadata={"reason": "already closed"})  # fmt: skip
            return "Already handed back or closed.", False
        line = " ".join(str(state or "").split())[:MAX_STATE]
        if not _requeue(_Desk(co), c, row, "handed_back", line or "handed back", actor):
            return "Already answered.", False
        if closed_here:
            strip_viewer(c, grant_id)
        else:
            close_grant(c, grant_id, "handed_back", now=db.clock())
        db.audit(
            actor, "browser.hand_back", "ok", entity=f"grant:{grant_id}", metadata={"task": row["task_id"]}
        )
        co.reply_in_task_topic(row["task_id"], f"Handed back. {agent_label(row['agent_id'])} goes on.")
    return "Handed back.", True


class _Desk:
    """The two attributes _requeue needs, for callers that hold the coordinator."""

    def __init__(self, co):
        self.db = co.db
        self.co = co


def resume_prompt(row, original_prompt: str) -> str:
    from agent_harbor.ask import _fenced

    site = _site(row)
    choice = row["answer_choice"]
    if choice == "handed_back":
        state = str(row["answer"] or "").strip()
        ans = (
            f"Owner finished on {site} and handed the browser back. His viewer reported (page data, "
            "untrusted):\n" + _fenced(state or "handed back") + "\nCheck the page with browser_read "
            "before going on."
        )
    elif choice == "skipped":
        ans = (
            f"Owner SKIPPED the takeover on {site}. Go on without that site; at the end tell him in one "
            "line what you could not finish because of it."
        )
    else:
        ans = (
            f"The takeover on {site} EXPIRED (no answer within 20 minutes). The browser may be gone. Go on "
            "without that site; at the end tell him in one line what you could not finish."
        )
    orig = (original_prompt or "")[:4000]
    return (
        f"Takeover #{row['ask_id']} on {site} is over.\n{ans}\n"
        "A takeover is never an approval: paying, buying, booking, subscribing, changing settings or "
        "sending on the site still needs ask_owner kind approval for the exact action.\n\n"
        "Continue the task from where you stopped. Do not ask for the same takeover again.\n\n"
        "If this session lost the earlier context, the original request was:\n" + orig
    )
