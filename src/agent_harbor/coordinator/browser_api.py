"""Browser viewer endpoints on the coordinator (the design notes, 7.5; task 0111 B3).

Two worker-token endpoints under /v1 (the api.py middleware authenticates them first):

- `POST /v1/browser/verify`: the browser host forwards the Mini App's `Telegram.WebApp.initData`
  and the grant token it got in the page URL. The coordinator checks, failing closed on any miss:
  the initData HMAC (Telegram's rule: secret = HMAC_SHA256(key "WebAppData", bot token), then
  HMAC_SHA256(secret, data-check-string), constant-time compare) with the token of the bot that
  sent the card for that scope (personal bot; a family scope needs the family bot, which does not
  exist yet, so it is refused); `auth_date` at most 15 minutes old and at most 60 s in the future;
  `user.id` in `ask.answerers(cfg, scope)` (today 1000000001); `sha256(token)` matches a grant of
  exactly this person, scope and task that is open and not expired; a takeover grant's task must
  still be parked on its Ask; a watch grant never outlives the browser. Every answer is audited
  (`browser.verify`, ok or the reason), never with the token or the initData.
  Actions: `open` (first open pins the Telegram user and tailnet login and cuts the expiry to 15
  minutes from now), `check` (the same checks, nothing changes), `extend` (takeover only, once,
  +15 min), `hand_back` (takeover only, single use: the grant closes with outcome handed_back, so
  the token stops working; B2's Ask answer is called through `HAND_BACK_HOOKS`).
- `POST /v1/browser/grant`: the host asks for a watch grant once it knows the site (design 7.5).
  The coordinator makes the 32-byte token, stores only its sha256, and posts the quiet [Watch]
  card itself (gateway/browser_cards.py); the raw token exists only in the button URL and is never
  returned, stored or logged. Setting `browser.watch_card` off, a task that did not come from his
  private chat, or no recorded viewer port: no grant, no card.

The bot tokens are passed in by coordinator/main.py and never leave this process.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agent_harbor import ask as ask_policy
from agent_harbor.db.repository import FINAL_TASK_STATES, iso
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.browser_api")

INIT_DATA_MAX = 4096
INIT_MAX_AGE_S = 15 * 60  # design 7.2 step 3
INIT_FUTURE_S = 60
SESSION_S = 15 * 60  # 15 minutes from first open
EXTEND_S = 15 * 60  # the one [+15 min]
WATCH_LIFE_S = 60 * 60  # an unopened watch grant: never past the host's absolute limit
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")  # secrets.token_urlsafe(32)
SITE_RE = re.compile(r"^[a-z0-9.-]{1,253}$")
TAILNET_HOST = SETTINGS.tailnet_host  # design 6; HARBOR_BROWSER_TAILNET_HOST overrides
ACTIONS = ("open", "check", "extend", "hand_back")


# B2 (0110) / integration: callables (service, grant_row, state_line) -> None that answer the
# takeover Ask with answer_choice "handed_back" and re-queue the task. The grant is already closed
# (single use) when they run; a hook failure is logged and audited, never re-opens the grant.
def _b2_hand_back(service, grant, state: str) -> None:
    """0117 I2: B2's takeover Ask answer (handed_back) for a grant B3 has just closed."""
    from agent_harbor.browser import takeover as T

    if grant["mode"] != "takeover" or grant["opened_by"] is None:
        return
    uid = int(grant["opened_by"])  # the Telegram user B3 pinned on first open (checked again there)
    T.hand_back(service, int(grant["grant_id"]), user_id=uid, state=state, viewer_closed=True)


HAND_BACK_HOOKS: list[Callable] = [_b2_hand_back]


# ---- initData (Telegram Mini App) ----------------------------------------------------------------


def bot_secret(bot_token: str) -> bytes:
    return hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()


def data_check_string(fields: dict[str, str]) -> str:
    return "\n".join(f"{k}={fields[k]}" for k in sorted(fields) if k != "hash")


def sign_init_data(fields: dict[str, str], bot_token: str) -> str:
    """The initData string Telegram would send for these fields (tests and the proof step)."""
    body = {k: v for k, v in fields.items() if k != "hash"}
    h = hmac.new(bot_secret(bot_token), data_check_string(body).encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**body, "hash": h})


@dataclass(frozen=True)
class InitCheck:
    ok: bool
    reason: str = ""
    user_id: int | None = None
    auth_date: int | None = None


def _parse(init_data: str) -> dict[str, str] | None:
    if not isinstance(init_data, str) or not init_data or len(init_data) > INIT_DATA_MAX:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    out: dict[str, str] = {}
    for k, v in pairs:
        if k in out:  # a repeated field could hide a second value from the check string
            return None
        out[k] = v
    return out


def _hmac_ok(fields: dict[str, str], bot_token: str) -> bool:
    got = fields.get("hash", "")
    if not re.fullmatch(r"[0-9a-f]{64}", got or ""):
        return False
    want = hmac.new(
        bot_secret(bot_token), data_check_string(fields).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(want, got)


def check_init_data(
    init_data: str,
    bot_token: str | None,
    now: datetime,
    *,
    other_tokens: tuple[str, ...] = (),
    max_age_s: float | None = None,
) -> InitCheck:
    """The signature and time checks of design 7.2 step 3 (not the user list: the caller does that
    with the grant's scope). `other_tokens`: the other bots we run, only to name the reason."""
    fields = _parse(init_data)
    if fields is None:
        return InitCheck(False, "malformed initData")
    if "hash" not in fields:
        return InitCheck(False, "no hash")
    if not bot_token:
        return InitCheck(False, "no bot for this scope")
    if not _hmac_ok(fields, bot_token):
        if any(t and _hmac_ok(fields, t) for t in other_tokens):
            return InitCheck(False, "wrong bot")
        return InitCheck(False, "bad signature")
    try:
        auth = int(fields.get("auth_date", ""))
    except ValueError:
        return InitCheck(False, "no auth_date")
    ts = now.timestamp()
    if auth > ts + INIT_FUTURE_S:
        return InitCheck(False, "auth_date in the future", auth_date=auth)
    if ts - auth > (INIT_MAX_AGE_S if max_age_s is None else max_age_s):
        return InitCheck(False, "stale initData", auth_date=auth)
    try:
        user = json.loads(fields.get("user", ""))
    except ValueError:
        user = None
    uid = user.get("id") if isinstance(user, dict) else None
    if not isinstance(uid, int) or isinstance(uid, bool):
        return InitCheck(False, "no user", auth_date=auth)
    return InitCheck(True, "", user_id=uid, auth_date=auth)


def bot_for_scope(scope: str) -> str:
    """Which bot sends the cards of this scope (family cards go through the family bot)."""
    return "family" if str(scope or "").startswith("family:") else "personal"


# ---- grants (browser_grant, migration 0043) ------------------------------------------------------


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def create_grant(
    db,
    *,
    caller: str,
    scope: str,
    owner: str,
    person: str,
    task_id: int,
    mode: Literal["takeover", "watch"],
    site: str,
    expires_at: datetime,
    reason: str = "",
    ask_id: int | None = None,
    session_id: int | None = None,
) -> tuple[int, str]:
    """A new grant row; returns (grant_id, raw token). Only the hash is stored: the caller puts the
    raw token into exactly one button URL and drops it (B2's takeover card uses this too)."""
    if mode not in ("takeover", "watch"):
        raise ValueError("mode must be takeover or watch")
    for name, v in (("person", person), ("scope", scope), ("caller", caller)):
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{name} is required")
    from agent_harbor.browser import takeover as T

    # 0117 I2: one grant writer for both cards (B2's takeover Ask, B3's [Watch])
    now = db.clock()
    with db.tx() as c:
        gid, token = T.create_grant(
            c,
            caller=caller,
            scope=scope,
            owner=owner or person,
            person=person,
            task_id=int(task_id),
            mode=mode,
            site=site,
            reason=reason,
            now=now,
            ttl_s=max(0.0, (expires_at - now).total_seconds()),
            ask_id=ask_id,
            session_id=session_id,
        )
    return gid, token


def viewer_url(token: str, https_port: int, host: str = TAILNET_HOST) -> str:
    from agent_harbor.browser import takeover_card

    return takeover_card.viewer_url(f"https://{host}:{int(https_port)}", token)


def _session_closed(db, session_id) -> bool:
    if session_id is None:
        return False
    r = db.one("SELECT closed_at FROM browser_session WHERE session_id=?", (session_id,))
    return r is None or r["closed_at"] is not None


def _session_deadline(db, session_id) -> datetime | None:
    if session_id is None:
        return None
    r = db.one("SELECT deadline_at FROM browser_session WHERE session_id=?", (session_id,))
    return _ts(r["deadline_at"]) if r is not None else None


# ---- the endpoints ------------------------------------------------------------------------------


class VerifyIn(BaseModel):
    token: str = Field(max_length=100)
    init_data: str = Field(max_length=INIT_DATA_MAX)
    person: str = Field(min_length=1, max_length=100)
    scope: str = Field(min_length=1, max_length=200)
    task_id: int
    action: Literal["open", "check", "extend", "hand_back"] = "check"
    tailnet_login: str | None = Field(default=None, max_length=200)
    state: str | None = Field(
        default=None, max_length=300
    )  # hand back: "page now: ..., human check gone: ..."


class GrantIn(BaseModel):
    mode: Literal["watch"] = "watch"  # takeover grants come with their Ask (B2: create_grant)
    person: str = Field(min_length=1, max_length=100)
    scope: str = Field(min_length=1, max_length=200)
    caller: str = Field(min_length=1, max_length=100)
    task_id: int
    site: str = Field(min_length=1, max_length=253)
    session_id: int | None = None
    https_port: int | None = Field(default=None, ge=1, le=65535)  # the recorded tailnet port


def register(
    app: FastAPI,
    service,
    bot_tokens: dict[str, str] | None = None,
    *,
    cards=None,
) -> None:
    """bot_tokens: {"personal": <token>, "family": <token>} (missing = that bot's scopes are refused).
    cards: the [Watch] card sender (gateway/browser_cards.BrowserCards); also settable later as
    app.state.browser_cards (main.py builds the gateway after the app)."""
    db, cfg = service.db, service.cfg
    tokens = {k: v for k, v in (bot_tokens or {}).items() if v}
    app.state.browser_cards = cards

    def worker(request: Request) -> str:
        agent = getattr(request.state, "agent", None)
        if agent is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        return agent

    def refuse(agent: str, reason: str, gid: int | None, body: VerifyIn, **meta) -> JSONResponse:
        db.audit(
            agent,
            "browser.verify",
            "refused",
            entity=f"grant:{gid}" if gid is not None else f"task:{body.task_id}",
            metadata={"reason": reason, "action": body.action, "scope": body.scope, **meta},
        )
        return JSONResponse({"ok": False, "reason": reason}, status_code=403)

    @app.post("/v1/browser/verify")
    async def browser_verify(body: VerifyIn, agent: str = Depends(worker)):
        now = db.clock()
        bot = bot_for_scope(body.scope)
        others = tuple(t for k, t in tokens.items() if k != bot)
        # review r1 should-fix 11: check and hand back on an opened grant accept the initData of that
        # opening until the grant expires (after a +15 min extension the 15 min initData is old);
        # the age is bound to the grant below. open and extend still need fresh initData.
        late_ok = body.action in ("check", "hand_back")
        chk = check_init_data(
            body.init_data, tokens.get(bot), now, other_tokens=others, max_age_s=10**9 if late_ok else None
        )
        if not chk.ok:
            return refuse(agent, chk.reason, None, body)
        if chk.user_id not in ask_policy.answerers(cfg, body.scope):
            return refuse(agent, "user is not an answerer of this scope", None, body, user_id=chk.user_id)
        if not TOKEN_RE.fullmatch(body.token or ""):
            return refuse(agent, "bad token", None, body)
        g = db.one("SELECT * FROM browser_grant WHERE token_hash=?", (token_hash(body.token),))
        if g is None:
            return refuse(agent, "no such grant", None, body)
        gid = int(g["grant_id"])
        if (g["person"], g["scope"], int(g["task_id"])) != (body.person, body.scope, body.task_id):
            return refuse(agent, "grant of another person, scope or task", gid, body)
        if g["closed_at"] is not None or g["outcome"] is not None:
            return refuse(agent, f"grant closed ({g['outcome'] or 'closed'})", gid, body)
        exp = _ts(g["expires_at"])
        if exp is None or now >= exp:
            return refuse(agent, "grant expired", gid, body)
        if g["opened_by"] is not None and int(g["opened_by"]) != chk.user_id:
            return refuse(agent, "grant opened by another user", gid, body)
        if late_ok and chk.auth_date is not None and now.timestamp() - chk.auth_date > INIT_MAX_AGE_S:
            opened = _ts(g["opened_at"])
            if opened is None or chk.auth_date < opened.timestamp() - INIT_MAX_AGE_S:
                return refuse(agent, "stale initData", gid, body)
        if g["tailnet_login"] and body.tailnet_login != g["tailnet_login"]:
            return refuse(agent, "tailnet login changed", gid, body)
        mode = g["mode"]
        if mode == "takeover":
            a = (
                db.one("SELECT task_id, status FROM ask_request WHERE ask_id=?", (g["ask_id"],))
                if g["ask_id"] is not None
                else None
            )
            if a is None or int(a["task_id"]) != int(g["task_id"]) or a["status"] != "pending":
                return refuse(agent, "task is not parked on this takeover", gid, body)
        else:
            t = db.one("SELECT status FROM task WHERE task_id=?", (g["task_id"],))
            if t is None or t["status"] in FINAL_TASK_STATES:
                return refuse(agent, "task finished", gid, body)
        if _session_closed(db, g["session_id"]):
            return refuse(agent, "browser closed", gid, body)
        if mode == "watch" and body.action in ("extend", "hand_back"):
            return refuse(agent, f"watch mode: {body.action} refused", gid, body)

        deadline = _session_deadline(db, g["session_id"])
        new_exp = exp
        sets: dict[str, object] = {}
        if body.action in ("open", "check") and g["opened_at"] is None:
            if body.action == "check":
                return refuse(agent, "grant not opened yet", gid, body)
            new_exp = min(exp, now + timedelta(seconds=SESSION_S))
            sets = {
                "opened_at": iso(now),
                "opened_by": chk.user_id,
                "tailnet_login": body.tailnet_login,
                "expires_at": iso(new_exp),
            }
        elif body.action == "extend":
            if g["extended_at"] is not None:
                return refuse(agent, "already extended once", gid, body)
            new_exp = exp + timedelta(seconds=EXTEND_S)
            if deadline is not None:
                new_exp = min(new_exp, deadline)
            sets = {"extended_at": iso(now), "expires_at": iso(new_exp)}
        elif body.action == "hand_back":
            sets = {"closed_at": iso(now), "outcome": "handed_back"}
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            with db.tx() as c:
                # the WHERE makes every change single use: a second hand back or extension loses
                cur = c.execute(
                    f"UPDATE browser_grant SET {cols} WHERE grant_id=? AND closed_at IS NULL"
                    + (" AND extended_at IS NULL" if body.action == "extend" else "")
                    + (" AND opened_at IS NULL" if "opened_at" in sets else ""),
                    (*sets.values(), gid),
                )
            if cur.rowcount != 1:
                return refuse(agent, "grant changed meanwhile", gid, body)
        if body.action == "hand_back":
            for hook in list(HAND_BACK_HOOKS):
                try:
                    hook(service, g, (body.state or "")[:300])
                except Exception as e:  # noqa: BLE001 - the grant stays closed either way
                    log.warning("hand back hook failed: %s", type(e).__name__)
                    db.audit(agent, "browser.hand_back", "hook_failed", entity=f"grant:{gid}")
        if deadline is not None:
            new_exp = min(new_exp, deadline)
        db.audit(
            agent,
            "browser.verify",
            "ok",
            entity=f"grant:{gid}",
            metadata={"action": body.action, "mode": mode, "scope": body.scope, "user_id": chk.user_id},
        )
        return {
            "ok": True,
            "grant_id": gid,
            "mode": mode,
            "site": g["site"],
            "expires_at": new_exp.timestamp(),
            "user_id": chk.user_id,
            "extended": bool(g["extended_at"]) or body.action == "extend",
            "closed": body.action == "hand_back",
        }

    @app.post("/v1/browser/grant")
    async def browser_grant(body: GrantIn, agent: str = Depends(worker)):
        from agent_harbor.awareness import settings as aw_settings

        site = body.site.strip().lower()
        if not SITE_RE.fullmatch(site):
            raise HTTPException(status_code=422, detail="site must be a domain")
        if agent not in db.task_participants(body.task_id):
            raise HTTPException(status_code=404, detail="no such task for this worker")
        t = db.one(
            "SELECT t.status, t.kind, c.chat_id, c.message_thread_id FROM task t"
            " JOIN conversation c ON c.conversation_id = t.conversation_id WHERE t.task_id=?",
            (body.task_id,),
        )
        if t is None or t["status"] in FINAL_TASK_STATES:
            raise HTTPException(status_code=409, detail="task finished")

        def no(why: str) -> dict:
            db.audit(agent, "browser.grant", "skipped", entity=f"task:{body.task_id}", metadata={"why": why})
            return {"ok": True, "card": False, "why": why}

        try:
            on = bool(aw_settings.effective(db, body.person, body.scope, "browser.watch_card"))
        except KeyError:
            on = True
        if not on:
            return no("browser.watch_card is off")
        # only a task that came from his private chat gets a card (a private chat id = his user id)
        if int(t["chat_id"]) not in ask_policy.answerers(cfg, body.scope):
            return no("task did not come from a private chat")
        if body.https_port is None:
            return no("viewer port not recorded")
        open_ = db.one(
            "SELECT grant_id FROM browser_grant WHERE task_id=? AND mode='watch' AND closed_at IS NULL"
            " AND (session_id IS ? OR session_id = ?)",
            (body.task_id, body.session_id, body.session_id),
        )
        if open_ is not None:
            return no("a watch card exists for this browser")
        cards = getattr(app.state, "browser_cards", None)
        if cards is None:
            return no("no card sender")
        now = db.clock()
        deadline = _session_deadline(db, body.session_id) or (now + timedelta(seconds=WATCH_LIFE_S))
        gid, token = create_grant(
            db,
            caller=body.caller,
            scope=body.scope,
            owner=body.person,
            person=body.person,
            task_id=body.task_id,
            mode="watch",
            site=site,
            reason="watch",
            expires_at=min(deadline, now + timedelta(seconds=WATCH_LIFE_S)),
            session_id=body.session_id,
        )
        thread = int(t["message_thread_id"] or 0) or None
        try:
            mid = await cards.post_watch(
                int(t["chat_id"]), thread, agent, site, viewer_url(token, body.https_port, cards.tailnet_host)
            )
        except Exception as e:  # noqa: BLE001 - no card: the grant is useless, close it
            mid = None
            log.warning("watch card not sent: %s", type(e).__name__)
        del token  # the raw token lived only for the button URL
        if mid is None:
            with db.tx() as c:
                c.execute(
                    "UPDATE browser_grant SET closed_at=?, outcome='refused' WHERE grant_id=?",
                    (db.now(), gid),
                )
            db.audit(agent, "browser.grant", "card_failed", entity=f"grant:{gid}")
            return {"ok": False, "card": False, "grant_id": gid, "why": "card not sent"}
        with db.tx() as c:
            c.execute("UPDATE browser_grant SET message_id=? WHERE grant_id=?", (int(mid), gid))
        db.audit(
            agent, "browser.grant", "ok", entity=f"grant:{gid}", metadata={"mode": "watch", "site": site}
        )
        return {"ok": True, "card": True, "grant_id": gid}
