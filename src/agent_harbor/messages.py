"""Text messages: triage, executor rules, filters, attention signals, reply nudges and `/texts`
(the design notes, 6, 7; contract by N0 0099, filled by M2 0108).
Tables `text_chat`, `text_handle` (0042); no schema change.

Where each part runs (CLAUDE.md Rule 1: the coordinator never runs a model or opens chat.db):

Worker side (called by worker/engine_messages.run_messages, inside the worker LaunchAgent):
    triage_items(cfg, eng, items, tick) -> dict
        M1's hand-off. Deterministic waits first (quiet hours, the 10-minute batch window unless an
        important contact wrote, the engine budget, the memory gate): {"wait": why} keeps the
        cursor, nothing is marked seen, the texts are read again next run. Then his ignore rules
        (no model), the deterministic spam score, the restricted triage session (role
        triage_text, Sonnet, no tools, --json-schema; engine/triage.py texts variant) in chunks of
        20, executor.decide_text (allowlist) and executor.perform for reminders and events. The
        result holds no text: verdicts, Shelly's summaries and proposals, the link domains only.
    check_replies(eng, path, state_dir) -> dict
        design 6.3: for the open "needs reply" chats in the lease, whether he wrote there since
        (messages_store.replied_since: yes/no and the time, never the text).

Coordinator side (DB work only):
    lease_extra(c, job, person, scope, now) -> dict      (messages_watch.lease, under "triage")
    record_triage(co, job, person, scope, rep)           (messages_watch.record, first-seen texts)
    filtered(c, person, scope, item) -> str | None       (design 4.4, the coordinator's own check)
    tick(co, now)                                        (hook `messages`, every 60 s)
        closes "needs reply" items after 48 h (folded into the brief once) and posts the reply
        cards that triage proposed, through M4's messages_send.propose, never in quiet hours.
    attention_signals(co, now) -> list[Signal]           (attention producer `texts`)
        the one reply nudge: a chat with someone in messages.important, unanswered for
        messages.reply_nudge_h hours (default 3), outside quiet hours; never twice for an open
        item and at most one per chat per local day.

Texts are T3 (design 8): every text is fenced and never an instruction. A "send", "reply" or
"unsubscribe" inside a text becomes nothing by itself: the only send path is a text_reply
proposal, which code checks (known contact, needs reply, recipient from the item, no link) and
which only ever becomes M4's approval card bound to the payload hash.

Delete and junk (handoff decision 3): mute, mark handled, filter on our side (muted and spam chats
are filtered by the probe before triage) and one line with the iPhone tap, since macOS cannot
script delete or report spam (design 7.1).

Engine ops (catalog: Shelly, personal scopes): `texts_list` (read), `text_mute`, `text_unmute`,
`text_mark_handled` (with `junk` / `delete`). Sending is messages_send.py (M4).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor.awareness._contract import Result
from agent_harbor.claude_result import session_error
from agent_harbor.role_seam import worker_attr, worker_module

log = logging.getLogger("agent_harbor.messages")

AVAILABLE_OPS: frozenset[str] = frozenset({"texts_list", "text_mute", "text_unmute", "text_mark_handled"})
SWITCH = "messages_watch"
SEEN_SOURCE = "messages:local"  # = messages_watch.SEEN_SOURCE
CHUNK = 20  # design 4.4: at most 20 items per triage run
MAX_CHUNKS = 3  # a scan returns at most 50 texts
BATCH_WINDOW_S = 600  # design 4.4: the 10-minute wait unless an important contact wrote
OPEN_MAX_AGE_S = 48 * 3600  # design 6.3: a needs-reply item closes after 48 h
OPEN_IN_LEASE = 10  # reply checks per probe (each is one short child process)
CARDS_PER_TICK = 3
NUDGE_CATEGORY = "messages:nudge"
IPHONE_SPAM_TAP = "on your iPhone, swipe left on the chat > Delete and Report Spam"
IPHONE_DELETE_TAP = (
    "on your iPhone, swipe left on the chat > Delete (with Messages in iCloud it deletes on all your devices)"
)
BANK_LINE = "Banks and carriers do not ask for codes or payments by text."

_LINK = re.compile(
    r"(?i)\b(?:https?://|www\.)?((?:[a-z0-9-]{1,63}\.)+(?:com|net|org|ly|co|io|info|xyz|top|me|us|link|app|"
    r"site|online|gl|to|cc|biz|live|mx|es)(?=[/\s]|$))(?:/\S*)?"
)
_MONEY = re.compile(
    r"(?i)(\$\s?\d|usd|\bpay(ment)?\b|\btoll\b|\bbank\b|\baccount\b|\bcard\b|refund|prize|\bwon\b|winner|"
    r"gift card|invoice|overdue|suspend|locked|\bpago\b|cuenta|tarjeta|banco|premio|multa|peaje|reembolso)"
)
_URGENT = re.compile(r"(?i)(urgent|immediately|final notice|act now|within 24|expire|urgente|inmediat)")
_STOP = re.compile(r"(?i)(\breply\s+(stop|yes|y|si|sí)\b|\bresponde\s+(stop|si|sí)\b|\btext\s+back\b)")


# ---- shared small helpers ---------------------------------------------------------------------------


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo is not None else d.replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _norm(v) -> str:
    return " ".join(str(v or "").split()).casefold()


def _important_set(values) -> set[str]:
    return {_norm(v) for v in (values or []) if isinstance(v, str) and v.strip()}


def link_hosts(text: str) -> list[str]:
    """The link domains of a text (shown as "link to bit.ly"; links are never opened)."""
    out: list[str] = []
    for m in _LINK.finditer(text or ""):
        h = m.group(1).lower().strip(".")
        if h not in out:
            out.append(h)
    return out[:3]


def spam_score(item: dict) -> dict:
    """Design 7.2's deterministic part: stranger, link, money or urgency words, "reply STOP/YES".
    Code never marks spam on this score alone; it needs triage's `likely` too."""
    text = str(item.get("text") or "")
    hosts = link_hosts(text)
    stranger = item.get("sender_kind") != "contact"
    money = bool(_MONEY.search(text))
    score = (
        int(stranger)
        + int(bool(hosts))
        + int(money or bool(_URGENT.search(text)))
        + int(bool(_STOP.search(text)))
    )
    return {"score": score, "link_hosts": hosts, "money": money}


def _sender_display(m: dict, relations: dict | None = None) -> str:
    """How triage and signals name a sender. Names are T3 data (quoted in signals)."""
    kind, handle = m.get("sender_kind"), str(m.get("handle") or "")
    if kind == "short_code":
        return f"short code {handle}"
    name = str(m.get("contact_name") or "").strip()
    if kind == "contact" and name:
        rel = str((relations or {}).get(handle) or "").strip()
        return f"{name} ({rel})" if rel else name
    tail = handle[-4:] if len(handle) >= 4 else handle
    return f"an unknown number ending {tail}" if handle and "@" not in handle else "an unknown sender"


def _is_important(m: dict, important: set[str]) -> bool:
    if not important or m.get("sender_kind") != "contact":
        return False
    names = [m.get("contact_name"), m.get("handle")]
    return any(_norm(n) in important for n in names if n)


# ==== worker side ==========================================================================================


class Waiting(Exception):
    """A deterministic reason to triage later (cursor kept)."""


# Worker-only seams (Rule 1, 0117 I2 fix h): role_seam, refused in the coordinator process.
_EE = "agent_harbor.worker.engine_email"


def _engine_settings():
    return worker_attr(_EE, "EngineSettings").from_env()


def _memory_ok(s) -> tuple[bool, str]:
    return worker_attr(_EE, "_memory_ok")(s)


def _wait_reason(eng: dict, ex: dict, items: list[dict], now: float, s) -> str | None:
    if not ex:
        return "no triage settings in the lease"
    if ex.get("quiet"):
        return "quiet hours: texts are triaged after them"
    important = _important_set(ex.get("important"))
    last = _parse(ex.get("last_triage_at"))
    if (
        last is not None
        and now - last.timestamp() < BATCH_WINDOW_S
        and not any(_is_important(i, important) for i in items)
    ):
        return "batch window: the last texts triage ran less than 10 minutes ago"
    ok, why = _memory_ok(s)
    if not ok:
        return f"memory: {why}"
    return None


def _rule_reason(item: dict, rules: list) -> str | None:
    h = str(item.get("handle") or "").casefold()
    for r in rules or []:
        if isinstance(r, dict) and h and str(r.get("handle") or "").casefold() == h:
            return f"rule {r.get('id')}"
    return None


def _prompt_item(it: dict, relations: dict):
    from agent_harbor.engine import triage as T

    names = it.get("participant_names") if isinstance(it.get("participant_names"), dict) else {}
    parts = (
        [str(names.get(h) or "someone") for h in (it.get("participants") or [])] if it.get("is_group") else []
    )
    return T.TextTriageItem(
        key=str(it["key"]),
        sender=_sender_display(it, relations).replace("an unknown number", "unknown number"),
        service=str(it.get("service") or ""),
        when=str(it.get("when") or ""),
        text=str(it.get("text") or ""),
        text_state=str(it.get("text_state") or "ok"),
        group_name=str(it.get("group_name") or "") if it.get("is_group") else "",
        participants=parts,
        attachments=[a for a in (it.get("attachments") or []) if isinstance(a, dict)],
        context=[c for c in (it.get("context") or []) if isinstance(c, dict)],
    )


def run_session(
    cfg, prompt: str, keys: set[str], trackers, *, model: str, timeout_s: int, tick, work_root
):
    """One restricted texts triage session (worker only). Raises triage.TriageError."""
    import shutil
    import tempfile

    MS = worker_module("agent_harbor.connectors.messages_store")  # noqa: N806  worker only (Rule 1)
    from agent_harbor.engine import triage as T
    _invoke_triage = worker_attr(_EE, "_invoke_triage")
    _parse_output = worker_attr("agent_harbor.worker.runner_claude", "_parse_output")

    if MS._in_coordinator():  # CLAUDE.md Rule 1: never a model in the coordinator process
        raise T.TriageError("texts triage refused in the coordinator process")
    cmd = T.build_text_command(cfg.claude_bin, model)
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cwd = tempfile.mkdtemp(prefix="triage-text-", dir=work_root)
    try:
        code, out, err = _invoke_triage(cmd, prompt, cwd, timeout_s, tick, 5.0)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if code is None:
        raise T.TriageError("lease lost; texts triage stopped")
    data = _parse_output(out or "")
    if data is None or code != 0 or data.get("is_error"):
        raise T.TriageError(session_error("texts triage session", data, code, err))
    answer, kind = data.get("structured_output"), "structured_output"
    if answer is None:
        answer, kind = data.get("result"), "result"
    obj = T.parse_text_output(answer, keys, T.tracker_ids(trackers) if trackers else None)
    return {
        **obj,
        "cost_usd": data.get("total_cost_usd"),
        "num_turns": data.get("num_turns"),
        "duration_ms": data.get("duration_ms"),
        "raw_kind": kind,
    }


def _replied_for(person: str, scope: str, chats: list[dict], store: dict) -> dict[str, str]:
    """{chat_guid: time of his later message} for the chats he answered (never the text)."""
    MS = worker_module("agent_harbor.connectors.messages_store")  # noqa: N806  worker only (Rule 1)

    out: dict[str, str] = {}
    for ch in chats[:OPEN_IN_LEASE]:
        g, since = str(ch.get("chat_guid") or ""), ch.get("since")
        if not g or not since:
            continue
        try:
            r = MS.replied_since(person, scope, g, since, store.get("path"), state_dir=store.get("state_dir"))
        except Exception as e:  # noqa: BLE001 - busy / gate / timeout: checked again next probe
            log.info("reply check stopped: %s", type(e).__name__)
            break
        if r.ok and r.data.get("replied") and r.data.get("at"):
            out[g] = str(r.data["at"])
    return out


def check_replies(eng: dict, path=None, state_dir=None) -> dict[str, str]:
    """Worker hook (every probe): design 6.3 close-by-code for the open needs-reply chats."""
    ex = eng.get("triage") if isinstance(eng.get("triage"), dict) else {}
    chats = [c for c in (ex.get("open") or []) if isinstance(c, dict)]
    if not chats:
        return {}
    person, scope = str(eng.get("person") or ""), str(eng.get("scope") or "")
    store = {"path": str(path) if path else None, "state_dir": state_dir}
    return _replied_for(person, scope, chats, store)


def triage_items(cfg, eng: dict, items: list[dict], tick=lambda: True, *, now: float | None = None) -> dict:
    """M1's hand-off (worker side). Returns the report's `triage` block; never a text in it."""
    from agent_harbor.awareness.models import check_lease_model
    from agent_harbor.engine import executor as X
    from agent_harbor.engine import triage as T

    now = time.time() if now is None else now
    s = _engine_settings()
    ex = eng.get("triage") if isinstance(eng.get("triage"), dict) else {}
    why = _wait_reason(eng, ex, items, now, s)
    if why:
        return {"wait": why}
    person, scope = str(eng.get("person") or ""), str(eng.get("scope") or "")
    relations = ex.get("relations") if isinstance(ex.get("relations"), dict) else {}
    out: dict = {"items": [], "decisions": [], "effects": [], "filtered": {}, "meta": {}, "replied": {}}
    left = []
    for it in items:
        r = _rule_reason(it, ex.get("ignore_rules") or [])
        if r:
            out["filtered"][it["key"]] = r  # his "ignore texts from X": no model
            continue
        out["meta"][it["key"]] = spam_score(it)
        left.append(it)
    if not left:
        return out
    model = check_lease_model(eng.get("model"), "triage_text")
    trackers = [t for t in (ex.get("trackers") or []) if isinstance(t, dict)]
    brief = ex.get("brief") if isinstance(ex.get("brief"), str) and ex["brief"] else None
    from agent_harbor.engine.jobs import local_tz_name

    tz = str(eng.get("tz") or "") or local_tz_name()
    try:
        today = datetime.now(ZoneInfo(tz)).date().isoformat()
    except Exception:  # noqa: BLE001
        today = datetime.now().date().isoformat()
    cost, turns, ms, ran = 0.0, 0, 0, False
    for n in range(0, min(len(left), CHUNK * MAX_CHUNKS), CHUNK):
        chunk = left[n : n + CHUNK]
        prompt = T.build_text_prompt(
            [_prompt_item(i, relations) for i in chunk],
            today,
            tz,
            [str(p) for p in (ex.get("preferences") or [])],
            me=str(ex.get("me") or "Owner"),
            awareness=brief,
            trackers=trackers,
            profile=str(ex.get("profile") or "") or None,
        )
        res = run_session(
            cfg,
            prompt,
            {i["key"] for i in chunk},
            trackers,
            model=model,
            timeout_s=s.triage_timeout_s,
            tick=tick,
            work_root=s.state_dir / "tmp",
        )
        out["items"].extend(res.get("items") or [])
        out.setdefault("proposals", []).extend(res.get("proposals") or [])
        c = res.get("cost_usd")
        cost += float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else 0.0
        turns += int(res.get("num_turns") or 0)
        ms += int(res.get("duration_ms") or 0)
        ran = ran or res.get("raw_kind") in ("structured_output", "result")
    if len(left) > CHUNK * MAX_CHUNKS:  # cannot happen with a 50-text scan; recorded, never silent
        out["overflow"] = len(left) - CHUNK * MAX_CHUNKS
    out.update(
        cost_usd=round(cost, 6),
        num_turns=turns,
        duration_ms=ms,
        raw_kind="structured_output" if ran else "none",
        model=model,
    )
    if brief and ran:
        out["awareness_sha256"] = worker_attr(_EE, "awareness_sha")(brief)
    # the executor: recipients and chats come from the items, never from the model
    verdict = {v.get("item"): v for v in out["items"] if isinstance(v, dict)}
    xitems = [
        X.TextItem(
            key=i["key"],
            guid=str(i.get("guid") or ""),
            chat_guid=str(i.get("chat_guid") or ""),
            handle=str(i.get("handle") or ""),
            sender_kind=str(i.get("sender_kind") or "unknown"),
            is_group=bool(i.get("is_group")),
            service=str(i.get("service") or ""),
            relevance=(verdict.get(i["key"]) or {}).get("relevance"),
            needs_reply=(verdict.get(i["key"]) or {}).get("needs_reply") is True,
        )
        for i in left
    ]
    sw = X.read_connector_switch(s.connectors)
    pol_in = ex.get("policy") if isinstance(ex.get("policy"), dict) else {}
    pol = X.Policy(
        calendar_writes=bool(pol_in.get("calendar_writes", True)) and sw["calendar"],
        reminder_writes=sw["reminders"],
        writes_today=pol_in.get("writes_today") or {},
    )
    decisions = X.decide_text(
        out.pop("proposals", []),
        xitems,
        pol,
        groups=ex.get("groups") is not False,
        sms=ex.get("sms") is not False,
    )
    writes = [d for d in decisions if d.type in X.WRITE_TYPES and d.level in ("silent", "tell")]
    if writes:
        HarborMac = worker_attr(_EE, "HarborMac")  # noqa: N806

        exe = X.Executor(HarborMac(s.helper), X.Ledger(s.state_dir / "ledger"))
        out["effects"] = [e.as_dict() for e in exe.perform(writes, eng.get("known") or {})]
        out["connectors"] = {c: "failing" for c in exe.failing}
    out["decisions"] = [d.as_dict() for d in decisions]
    # a needs-reply he already answered (between the text and this run) is not opened at all
    store = eng.get("store") if isinstance(eng.get("store"), dict) else {}
    opened = [
        {"chat_guid": i["chat_guid"], "since": i.get("when")}
        for i in left
        if (verdict.get(i["key"]) or {}).get("needs_reply") is True and i.get("chat_guid")
    ]
    if opened and store:
        out["replied"] = _replied_for(person, scope, opened, store)
    return out


# ==== coordinator side ====================================================================================


def _setting(c, person: str, scope: str, key: str, fallback=None):
    from agent_harbor.awareness import attention as A

    return A.setting(c, person, scope, key, fallback)


def _conn(c):
    return c if isinstance(c, sqlite3.Connection) else c.conn


def _rows(c, sql: str, args=()) -> list:
    return list(_conn(c).execute(sql, args).fetchall())


def _one(c, sql: str, args=()):
    return _conn(c).execute(sql, args).fetchone()


def _tz(c, person: str, scope: str, cfg=None) -> str:
    from agent_harbor.awareness import attention as A

    return A.tz_for(c, person, scope, cfg)


def _quiet(c, person: str, scope: str, now: datetime, cfg=None) -> bool:
    from agent_harbor.awareness import attention as A

    return A.quiet_now(c, person, scope, now, _tz(c, person, scope, cfg))


def _text_rules(c, scope: str) -> list[dict]:
    """His deterministic ignore rules that name exactly one sender (a phone number or an address)."""
    try:
        rows = _rows(
            c,
            "SELECT rule_id, condition, effect FROM rule WHERE scope=? AND domain='engine'"
            " AND status='active' ORDER BY rule_id LIMIT 200",
            (scope,),
        )
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        try:
            cond, eff = json.loads(r[1]), json.loads(r[2])
        except (TypeError, ValueError):
            continue
        if (
            isinstance(cond, dict)
            and set(cond) == {"sender"}
            and isinstance(eff, dict)
            and eff.get("do") == "ignore"
        ):
            out.append({"id": int(r[0]), "handle": str(cond["sender"]).strip().lower()})
    return out[:100]


def _last_triage_at(c, owner: str, scope: str) -> str | None:
    try:
        r = _one(
            c,
            "SELECT MAX(created_at) FROM engine_usage WHERE owner=? AND scope=? AND kind='triage_text'",
            (owner, scope),
        )
    except sqlite3.Error:
        return None
    return r[0] if r and r[0] else None


def _brief_parts(c, job, person: str, scope: str, now) -> dict:
    """The trusted part of the prompt (outside the fence): the brief, instructions for texts, the
    tracker ids and his writing profile. Never raises."""
    from agent_harbor import profile as PF
    from agent_harbor.awareness import brief as BR
    from agent_harbor.engine import triage as T
    from agent_harbor.engine import triage_brief as TB

    out: dict = {}
    try:
        b = BR.for_triage(c, person, scope, agent_id=job["caller"], now=now)
        if b is not None and b.text:
            out["brief"] = b.text[: T.TEXT_AWARENESS_MAX]
        from agent_harbor.awareness import instructions as I

        out["preferences"] = [str(x)[:200] for x in I.for_triage(c, person, scope, domains=("general",))][:30]
        tl = TB.trackers(c, person, scope)
        if tl:
            out["trackers"] = tl
        prof = PF.writing_text(_conn(c), person)
        if prof:
            out["profile"] = prof
    except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError) as e:
        log.warning("texts triage brief not built for job %s: %s", job["job_id"], e)
    return out


def lease_extra(c, job, person: str, scope: str, now) -> dict:
    """Coordinator side, inside the lease transaction: everything the worker's triage needs that
    is not a text (design 4.1 brief, 4.4 batching and rules, 6.3 open items)."""
    from agent_harbor.engine import budget as B

    now = now if isinstance(now, datetime) else datetime.now(UTC)
    open_rows = _rows(
        c,
        "SELECT chat_guid, needs_reply_since FROM text_chat WHERE person=? AND scope=?"
        " AND needs_reply_since IS NOT NULL ORDER BY needs_reply_since LIMIT ?",
        (person, scope, OPEN_IN_LEASE),
    )
    relations = {
        r[0]: r[1]
        for r in _rows(
            c,
            "SELECT handle, relation FROM text_handle WHERE person=? AND scope=? AND relation IS NOT NULL",
            (person, scope),
        )
    }
    out = {
        "quiet": _quiet(c, person, scope, now),
        "important": sorted(_important_set(_setting(c, person, scope, "messages.important", []))),
        "last_triage_at": _last_triage_at(c, job["owner"], scope),
        "open": [{"chat_guid": r[0], "since": r[1]} for r in open_rows],
        "relations": relations,
        "ignore_rules": _text_rules(c, scope),
        "groups": _setting(c, person, scope, "access.messages.groups", True) is not False,
        "sms": _setting(c, person, scope, "access.messages.sms", True) is not False,
        "policy": {"calendar_writes": True, "writes_today": B.writes_today(_conn(c), scope, now)},
        "me": person[:1].upper() + person[1:],
        **_brief_parts(c, job, person, scope, now),
    }
    return out


def filtered(c, person: str, scope: str, item: dict) -> str | None:
    """The coordinator's deterministic filter for one text (design 4.4): muted, spam or handled-by-
    rule chats and his ignore rules. The probe applies muted/spam itself before any text leaves."""
    g = str(item.get("chat_guid") or "")
    if g:
        r = _one(
            c,
            "SELECT muted, spam FROM text_chat WHERE person=? AND scope=? AND chat_guid=?",
            (person, scope, g),
        )
        if r is not None and r[0]:
            return "muted"
        if r is not None and r[1]:
            return "spam"
        mute = _setting(c, person, scope, "messages.mute", []) or []
        if g in {str(x) for x in mute if isinstance(x, str)}:
            return "muted"
    rule = _rule_reason(item, _text_rules(c, scope))
    return rule


# ---- record (inside messages_watch.record, after the seen rows) -------------------------------------


def _chat(c, person: str, scope: str, guid: str):
    return _one(
        c, "SELECT * FROM text_chat WHERE person=? AND scope=? AND chat_guid=?", (person, scope, guid)
    )


def _drop_signal(c, signal_id) -> None:
    if signal_id:
        _conn(c).execute(
            "UPDATE signal SET state='dropped' WHERE signal_id=? AND state='new'", (int(signal_id),)
        )


def close_reply(
    c, person: str, scope: str, chat_id: int, now_iso: str, *, outbound_at=None, handled=None
) -> bool:
    """Close the open needs-reply item of one chat (by code, design 6.3). True if one was open."""
    row = _one(
        c,
        "SELECT needs_reply_since, needs_reply_signal_id FROM text_chat WHERE chat_id=? AND person=?"
        " AND scope=?",
        (chat_id, person, scope),
    )
    if row is None:
        return False
    _drop_signal(c, row[1])
    _conn(c).execute(
        "UPDATE text_chat SET needs_reply_since=NULL, needs_reply_signal_id=NULL,"
        " last_outbound_at=COALESCE(?, last_outbound_at), handled=COALESCE(?, handled), updated_at=?"
        " WHERE chat_id=?",
        (outbound_at, handled, now_iso, chat_id),
    )
    # a reply card not posted yet is no longer needed
    _conn(c).execute(
        "UPDATE engine_action SET state='rejected', reason='chat answered or closed before the card',"
        " updated_at=? WHERE scope=? AND type='text_reply' AND state='proposed' AND result IS NULL"
        " AND json_extract(payload, '$.chat_ref')=?",
        (now_iso, scope, chat_id),
    )
    # round 2 (0118 a): a posted card for this chat stops waiting (he answered or closed it): its
    # chat task is cancelled, so a later [Send] tap gets "no longer waiting" and nothing is sent
    for aid, res in _conn(c).execute(
        "SELECT action_id, result FROM engine_action WHERE scope=? AND type='text_reply'"
        " AND state='proposed' AND result IS NOT NULL AND json_extract(payload, '$.chat_ref')=?",
        (scope, chat_id),
    ).fetchall():
        try:
            tid = (json.loads(res or "{}").get("card") or {}).get("task_id")
        except (TypeError, ValueError, AttributeError):
            tid = None
        if isinstance(tid, int):
            _conn(c).execute(
                "UPDATE task SET status='cancelled', error='texts reply card no longer needed', updated_at=?"
                " WHERE task_id=? AND status='waiting_for_approval'",
                (now_iso, tid),
            )
        _conn(c).execute(
            "UPDATE engine_action SET state='rejected', reason='chat answered or closed after the card',"
            " updated_at=? WHERE action_id=?",
            (now_iso, aid),
        )
    return row[0] is not None


def _signal(c, job, person: str, **kw) -> int | None:
    from agent_harbor.awareness import attention as A

    try:
        sid, _ = A.submit(
            c,
            A.Signal(
                caller=job["caller"],
                scope=job["scope"],
                owner=job["owner"],
                person=person,
                source="texts",
                **kw,
            ),
        )
        return sid
    except ValueError as e:  # a malformed signal never costs the run
        log.warning("texts signal refused: %s", e)
        return None


def _one_line(text: str, n: int) -> str:
    from agent_harbor.engine.executor import strip_urls

    return " ".join(strip_urls(str(text or "")).split())[:n]


def _title_for(m: dict, v: dict, relations=None) -> str:
    who = _sender_display(m, relations)
    where = (
        f" in {json.dumps(str(m.get('group_name') or 'a group'), ensure_ascii=False)}"
        if m.get("is_group")
        else ""
    )
    summary = _one_line(v.get("summary"), 200)
    return f"Text from {who}{where}: {summary}" if summary else f"Text from {who}{where}"


def _task_of_run(c, run_id) -> int | None:
    if run_id is None:
        return None
    r = _one(c, "SELECT task_id FROM job_run WHERE run_id=?", (run_id,))
    return int(r[0]) if r and r[0] is not None else None


def _verdicts(tri: dict) -> dict:
    return {v.get("item"): v for v in (tri.get("items") or []) if isinstance(v, dict) and v.get("item")}


def record_triage(co, job, person: str, scope: str, rep: dict) -> None:
    """Coordinator side of one probe run (texts = first-seen only). Never raises for a bad report
    row; plain DB work."""
    from agent_harbor.engine import budget as B

    db = co.db
    now_iso = db.now()
    tri = rep.get("triage") if isinstance(rep.get("triage"), dict) else {}
    # 1. replies he wrote (closes the needs-reply items by code, design 6.3)
    replied = {**(rep.get("replied") or {}), **(tri.get("replied") or {})}
    with db.tx() as c:
        for g, at in replied.items():
            row = _chat(c, person, scope, str(g))
            if row is not None and row["needs_reply_since"] and str(at) >= str(row["needs_reply_since"]):
                close_reply(c, person, scope, int(row["chat_id"]), now_iso, outbound_at=str(at)[:40])
            elif row is not None:
                c.execute(
                    "UPDATE text_chat SET last_outbound_at=MAX(COALESCE(last_outbound_at,''), ?)"
                    " WHERE chat_id=?",
                    (str(at)[:40], row["chat_id"]),
                )
    if B.is_model_run(tri):
        with db.tx() as c:
            tid = _task_of_run(c, rep.get("run_id"))
        B.record(
            db,
            caller=job["caller"],
            scope=scope,
            owner=job["owner"],
            kind="triage_text",
            job_id=job["job_id"],
            run_id=rep.get("run_id"),
            task_id=tid,
            cost=tri.get("cost_usd"),
            model=tri.get("model"),
        )
    texts = {
        m["key"]: m
        for m in (rep.get("texts") or [])
        if isinstance(m, dict) and m.get("state") == "new" and isinstance(m.get("key"), str)
    }
    if not texts:
        return
    verdicts = _verdicts(tri)
    meta = tri.get("meta") if isinstance(tri.get("meta"), dict) else {}
    pre = tri.get("filtered") if isinstance(tri.get("filtered"), dict) else {}
    relations = {}
    item_ids: dict[str, int] = {}
    with db.tx() as c:
        for key, m in texts.items():
            ext = "msg:" + str(m.get("guid") or "")[:300]
            sid = _one(
                c, "SELECT item_id FROM seen_item WHERE source=? AND external_id=?", (SEEN_SOURCE, ext)
            )
            if sid is None:
                continue
            item_ids[key] = int(sid[0])
            why = pre.get(key) or filtered(c, person, scope, m)
            v = verdicts.get(key)
            state = "filtered" if why else ("triaged" if v else "untriaged")
            c.execute("UPDATE seen_item SET state=? WHERE item_id=?", (state, sid[0]))
            if why or not v:
                continue
            _apply_verdict(
                c, job, person, scope, m, v, meta.get(key) or {}, relations, now_iso, sid[0], replied
            )
            if v.get("facts"):
                from agent_harbor.engine import triage_brief as TB

                TB.store_facts(c, job, int(sid[0]), v.get("facts"))
    # 2. decisions (the worker's executor ran; the coordinator re-checks before it records)
    groups = _setting(db, person, scope, "access.messages.groups", True) is not False
    sms = _setting(db, person, scope, "access.messages.sms", True) is not False
    effects = {e.get("key"): e for e in (tri.get("effects") or []) if isinstance(e, dict)}
    with db.tx() as c:
        tid = _task_of_run(c, rep.get("run_id"))
    for n, d in enumerate(tri.get("decisions") or []):
        if isinstance(d, dict):
            try:
                _record_decision(
                    co, job, person, scope, d, n, texts, verdicts, item_ids, effects, rep, tid, groups, sms
                )
            except Exception:  # noqa: BLE001 - one bad decision never costs the run's record
                log.exception("texts decision %s not recorded", n)
    for name in tri.get("connectors") or {}:
        try:
            co.email.connector_failing(str(name)[:60], scope, "not_authorized or setup missing")
        except AttributeError:
            pass


def _apply_verdict(c, job, person, scope, m, v, mt, relations, now_iso, item_id, replied=None) -> None:
    """One triaged text: text_chat upkeep (needs reply, spam, handled) and its signal."""
    from agent_harbor.engine import executor as X

    row = _chat(c, person, scope, str(m.get("chat_guid") or ""))
    if row is None:
        return
    chat_id = int(row["chat_id"])
    stranger = m.get("sender_kind") != "contact"
    hosts = [h for h in (mt.get("link_hosts") or []) if isinstance(h, str)][:3]
    spam = stranger and v.get("spam") == "likely" and int(mt.get("score") or 0) >= 2
    link = f" (link to {', '.join(hosts)})" if hosts else ""
    if spam:
        # junk on our side: never pushed, filtered from now on, one line with the iPhone tap
        close_reply(c, person, scope, chat_id, now_iso, handled=1)
        # task 0141: junked and blocked on our side (muted + spam: filtered before triage from now
        # on; never unsubscribed, never answered). The digest says what was done, never asks.
        c.execute(
            "UPDATE text_chat SET spam=1, muted=1, handled=1, updated_at=? WHERE chat_id=?",
            (now_iso, chat_id),
        )
        extra = f" {BANK_LINE}" if mt.get("money") and hosts else ""
        _signal(
            c,
            job,
            person,
            category="messages:spam",
            ref=f"seen:{item_id}",
            title=(f"Junked a spam text from {_sender_display(m)}{link}; blocked on my side from now on.")[
                :300
            ],
            why=(_one_line(v.get("spam_why"), 200) + extra).strip(),
            urgency="today",
            dedupe_key=f"texts:spam:{chat_id}",
        )
        return
    urgency = X.cap_text_urgency(v.get("urgency"), str(m.get("sender_kind") or "unknown"))
    if urgency == "now":
        urgency = "today"  # design 4.5: no push at first (he saw it on his phone); the nudge pushes
    if stranger:
        urgency = "fyi"  # strangers: morning brief at most, usually silent
    title = _title_for(m, v, relations)
    answered = str((replied or {}).get(str(m.get("chat_guid") or "")) or "")
    if answered and answered >= str(m.get("when") or ""):
        # he already wrote in that chat after this text (6.3): nothing to open
        c.execute(
            "UPDATE text_chat SET last_outbound_at=MAX(COALESCE(last_outbound_at,''), ?) WHERE chat_id=?",
            (answered[:40], chat_id),
        )
        return
    if v.get("needs_reply") is True and v.get("relevance") != "ignore":
        since = row["needs_reply_since"]
        fresh = since is None
        since = since or str(m.get("when") or now_iso)
        sid = _signal(
            c,
            job,
            person,
            category="messages:needs_reply",
            ref=f"chat:{chat_id}",
            title=title + link,
            why="Needs your reply.",
            urgency="fyi" if stranger else "today",
            dedupe_key=f"texts:reply:{chat_id}:{since}",
        )
        c.execute(
            "UPDATE text_chat SET needs_reply_since=?,"
            " needs_reply_signal_id=COALESCE(?, needs_reply_signal_id),"
            " nudged_at=CASE WHEN ? THEN NULL ELSE nudged_at END, handled=0, updated_at=?"
            " WHERE chat_id=?",
            (since, sid, 1 if fresh else 0, now_iso, chat_id),
        )
        return
    if v.get("relevance") in ("act", "info"):
        _signal(
            c,
            job,
            person,
            category=f"messages:{v.get('relevance')}",
            ref=f"seen:{item_id}",
            title=title + link,
            why="",
            urgency=urgency,
            dedupe_key=f"texts:item:{item_id}",
        )


def _xitem(m: dict, v: dict | None):
    from agent_harbor.engine import executor as X

    return X.TextItem(
        key=str(m["key"]),
        guid=str(m.get("guid") or ""),
        chat_guid=str(m.get("chat_guid") or ""),
        handle=str(m.get("handle") or ""),
        sender_kind=str(m.get("sender_kind") or "unknown"),
        is_group=bool(m.get("is_group")),
        service=str(m.get("service") or ""),
        relevance=(v or {}).get("relevance"),
        needs_reply=(v or {}).get("needs_reply") is True,
    )


def _recheck(d: dict, m: dict | None, v: dict | None, groups: bool, sms: bool) -> str | None:
    """The coordinator's own checks on a worker decision (the reject reason, or None)."""
    from agent_harbor.engine import executor as X

    typ, level = str(d.get("type") or "?"), str(d.get("level") or "reject")
    if level == "reject":
        return None
    if typ not in X.TEXT_POLICY or level not in X.allowed_text_levels(typ):
        return f"level {level!r} not allowed for {typ}"
    if m is None:
        return "names a text that was not in this batch"
    it = _xitem(m, v)
    if it.relevance == "ignore" and typ not in X.TEXT_IGNORE_ALLOWS:
        return f"triage marked this text ignore; a {typ} contradicts that"
    if it.stranger and typ in X.STRANGER_BLOCKED:
        return f"from an unknown sender: no {typ}"
    if typ == "text_reply":
        why = X.text_reply_problem(it, groups=groups, sms=sms)
        if why:
            return why
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        want_chat, want_to = (it.chat_guid, "") if it.is_group else ("", it.handle)
        # task 0144: `defer` = held by the proposals safety limit (recorded, no card, no send)
        if p.get("chat") != want_chat or p.get("to") != want_to or level not in ("ask", "defer"):
            return "a reply's recipient must be the text's own chat"
        if not it.needs_reply:
            return "triage said this text needs no reply"
        body = str(p.get("body") or "")
        if not body or len(body) > X.MAX_TEXT_BODY or X._URL_RE.search(body):
            return "a reply body must be short and without links"
    if typ in X.WRITE_TYPES and level == "silent" and it.stranger:
        return "a write from an unknown sender must be announced (tell)"
    return None


def _record_decision(
    co, job, person, scope, d, n, texts, verdicts, item_ids, effects, rep, task_id, groups, sms
):
    from agent_harbor.engine import email_path as EP
    from agent_harbor.engine.store import EngineStore

    db = co.db
    store = EngineStore(db)
    key = d.get("item_key") if isinstance(d.get("item_key"), str) else None
    m = texts.get(key) if key else None
    v = verdicts.get(key) if key else None
    typ = str(d.get("type") or "?")[:40]
    level = str(d.get("level") or "reject")
    reason = str(d.get("reason") or "")[:300]
    why = _recheck(d, m, v, groups, sms)
    if why:
        level, reason = "reject", why
    ref = f"text:{m.get('guid')}" if m else None
    row = _chat(db, person, scope, str(m.get("chat_guid") or "")) if m else None
    if level == "reject" or not isinstance(d.get("payload"), dict):
        payload = {"ref": ref, "type": typ, "reason": reason, "run": rep.get("run_id"), "n": n}
        target = "rejected"
        level = "reject"
    else:
        payload = dict(d["payload"])
        if typ == "text_reply" and row is not None:
            payload["chat_ref"] = int(row["chat_id"])
        target = str(d.get("target") or "")[:300]
    aid, created = store.propose_action(
        caller=job["caller"],
        scope=scope,
        owner=job["owner"],
        origin=f"item:text:{m.get('guid')}" if m else f"job:{job['job_id']}",
        type_=typ,
        target=target,
        payload=payload,
    )
    if not created:
        return
    state, result, matter_id, ext = None, None, None, None
    now_iso = db.now()
    if level == "reject":
        state = "rejected"
        db.audit(
            "engine",
            "engine.rejected",
            "rejected",
            entity=f"engine_action:{aid}",
            metadata={"type": typ, "reason": reason[:200], "ref": (ref or "")[:120]},
        )
    elif level == "defer":
        state = "proposed"
    elif typ == "ignore":
        state = "done"
    elif typ in ("mark_handled", "mute_chat") and row is not None:
        with db.tx() as c:
            close_reply(c, person, scope, int(row["chat_id"]), now_iso, handled=1)
            if typ == "mute_chat":
                c.execute(
                    "UPDATE text_chat SET muted=1, updated_at=? WHERE chat_id=?", (now_iso, row["chat_id"])
                )
            if level == "tell":
                what = "Muted on my side" if typ == "mute_chat" else "Marked handled"
                _signal(
                    c,
                    job,
                    person,
                    category=f"messages:{typ}",
                    ref=f"chat:{row['chat_id']}",
                    title=f"{what}: texts with {_sender_display(m)} (/texts unmute {row['chat_id']})"[:300],
                    urgency="today",
                    dedupe_key=f"texts:{typ}:{aid}",
                )
        state = "done"
    elif typ == "text_reply":
        state = "proposed"  # the card is posted by tick() (M4's messages_send.propose), outside quiet hours
    elif typ == "ask":
        with db.tx() as c:
            _signal(
                c,
                job,
                person,
                category="messages:ask",
                ref=f"action:{aid}",
                title=_one_line(f"About a text from {_sender_display(m)}: {payload.get('question')}", 300),
                why="Only you can decide; answer in chat.",
                urgency="today",
                dedupe_key=f"texts:ask:{aid}",
            )
        state = "done"
    elif typ == "matter_open":
        matter_id = _open_matter(co, job, scope, m, payload)
        state = "done" if matter_id is not None else "proposed"
    else:
        eff = effects.get(d.get("key")) if level in ("silent", "tell") else None
        if eff is not None and eff.get("state") in EP.STATE_OF_EFFECT:
            state = EP.STATE_OF_EFFECT[eff["state"]]
            ext = eff.get("external_id")
            result = json.dumps(
                {k: eff.get(k) for k in ("code", "error", "upsert", "owner") if eff.get(k) is not None}
            )
            if state == "done" and level == "tell":
                with db.tx() as c:
                    _signal(
                        c,
                        job,
                        person,
                        category=f"messages:{typ}",
                        ref=f"action:{aid}",
                        title=_one_line(
                            f"Added from a text by {_sender_display(m)}: {payload.get('title')}", 300
                        ),
                        urgency="today",
                        dedupe_key=f"texts:write:{aid}",
                    )
    with db.tx() as c:
        c.execute(
            "UPDATE engine_action SET decision=?, reason=?, state=COALESCE(?, state),"
            " external_id=COALESCE(?, external_id), result=COALESCE(?, result), job_run_id=?,"
            " seen_item_id=?, task_id=?, matter_id=COALESCE(?, matter_id), updated_at=? WHERE action_id=?",
            (
                level,
                reason,
                state,
                ext,
                result,
                rep.get("run_id"),
                item_ids.get(key),
                task_id,
                matter_id,
                db.now(),
                aid,
            ),
        )


def _open_matter(co, job, scope: str, m: dict, payload: dict) -> int | None:
    """A matter from a text through the email path's matter port (keyed by the text's ref, so a
    retried triage finds it again)."""
    from agent_harbor.engine.email_matters import MatterSpec

    port = getattr(getattr(co, "email", None), "matters", None)
    if port is None or not port.available():
        return None
    nad, due = payload.get("next_action_date"), payload.get("due_date")
    spec = MatterSpec(
        caller=job["caller"],
        scope=scope,
        owner=job["owner"],
        origin=f"item:text:{m.get('guid')}",
        message_id=f"text:{m.get('guid')}",
        title=str(payload.get("title") or "")[:200],
        kind=str(payload.get("kind") or ""),
        next_action=str(payload.get("next_action") or ""),
        next_action_at=f"{nad}T09:00:00" if nad else co.db.now(),
        due_at=f"{due}T23:59:00" if due else None,
        priority=str(payload.get("priority") or "normal"),
        summary=f"From a text by {_sender_display(m)}"[:300],
    )
    try:
        return port.open_for_item(spec)
    except Exception as e:  # noqa: BLE001 - recorded as proposed; nothing lost
        log.warning("matter from a text not opened: %s", e)
        return None


# ---- tick and the nudge -------------------------------------------------------------------------------


def _send_api():
    """M4's card API through the N0 contract (messages_send.propose); kept to this one place."""
    from agent_harbor import messages_send

    return messages_send.propose


REPLY_TASK_PROMPT = (  # starts with messages_card.REPLY_TASK_PREFIX ([No] closes it in code)
    "Texts reply card for text chat #{chat} (from {origin}). Nothing to do until Owner answers "
    "the card. When this task resumes, follow his answer exactly: send only with the harbor-messages "
    "command the resume gives you, never another way; if he said No, do nothing and say so in one line."
)


def reply_card(
    co, person: str, scope: str, *, to: str = "", chat: str = "", body: str, chat_ref=None,
    caller: str | None = None, origin: str = "texts triage", resend_of: str | None = None,
) -> Result:
    """Round 2 (0118, item a): a real [Send] [Edit] [No] card for a reply text that triage proposed
    or that he typed in /texts reply.

    An Ask card needs a chat task (ask_request.task_id is NOT NULL and the [Send] answer resumes a
    task), so the coordinator creates one chat task for the Mac mini worker and parks M4's card on
    it in the same transaction (no worker can lease it in between; replan.ask does the same). The
    coordinator runs no model and sends nothing (Rule 1): on [Send] the task resumes on the worker,
    whose session runs `harbor-messages send --approval ask-<n>` with the exact hashed JSON
    (messages_card.resume_text); harbor-mac checks the approval and the payload hash again.
    [Edit] parks a new card on the same task; [No] closes the task in the coordinator, no model
    run (review r2; ask.AskDesk.answer, messages_card.is_reply_task matches this prompt's start)."""
    from agent_harbor.awareness import attention as A
    from agent_harbor.gateway.matters_topic import SHELLY

    db = co.db
    asks = getattr(co, "asks", None)
    if asks is None:
        return Result(False, "The send card cannot be posted from here.", {"error": "no_desk"})
    uid = A.chat_for(db, person, getattr(co, "cfg", None))
    if uid is None:
        return Result(False, "No Telegram chat for this person.", {"error": "no_chat"})
    _thread, conv_id = A.place(db, uid)
    with db.tx() as c:
        tid = db.create_task(
            conv_id,
            REPLY_TASK_PROMPT.format(chat=chat_ref if chat_ref is not None else "?", origin=origin),
            SHELLY,
            kind="chat",
        )
        db.audit("coordinator", "task.create", "ok", entity=f"task:{tid}", metadata={"texts_reply": chat_ref})
        res = _send_api()(
            db,
            person,
            scope,
            to=to,
            chat=chat,
            body=body,
            task_id=tid,
            asks=asks,
            agent_id=SHELLY,
            caller=caller or "shelly",
            resend_of=resend_of,  # task 0143: a re-approval card after a failed send
        )
        parked = isinstance(res, Result) and res.ok and bool((res.data or {}).get("parked"))
        if not parked:  # refused or not posted: the task never runs
            c.execute(
                "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                ("texts reply card not posted", db.now(), tid),
            )
    if parked:
        return Result(True, res.text, {**(res.data or {}), "task_id": tid})
    if isinstance(res, Result) and res.ok:
        return Result(False, "The send card was not posted.", {**(res.data or {}), "error": "not_parked"})
    return res


def _scopes_open(db) -> list[tuple[str, str]]:
    return [
        (r[0], r[1])
        for r in _rows(db, "SELECT DISTINCT person, scope FROM text_chat WHERE needs_reply_since IS NOT NULL")
    ]


def tick(co, now) -> None:
    """Hook `messages` (every 60 s, switch messages_watch): 48 h closes and the reply cards."""
    from agent_harbor.awareness import attention as A

    db = co.db
    now = now if isinstance(now, datetime) else datetime.now(UTC)
    now_iso = _iso(now)
    cutoff = _iso(now - timedelta(seconds=OPEN_MAX_AGE_S))
    for person, scope in _scopes_open(db):
        old = _rows(
            db,
            "SELECT chat_id, needs_reply_signal_id, caller, owner FROM text_chat WHERE person=? AND scope=?"
            " AND needs_reply_since IS NOT NULL AND needs_reply_since < ?",
            (person, scope, cutoff),
        )
        for chat_id, sig_id, caller, owner in old:
            with db.tx() as c:
                title = _one(c, "SELECT title FROM signal WHERE signal_id=?", (sig_id,)) if sig_id else None
                close_reply(c, person, scope, int(chat_id), now_iso)
                try:
                    A.submit(
                        c,
                        A.Signal(
                            caller=caller,
                            scope=scope,
                            owner=owner,
                            person=person,
                            source="texts",
                            category="messages:expired",
                            ref=f"chat:{chat_id}",
                            title=_one_line(
                                f"Still unanswered after 2 days: {title[0] if title else 'a text'}", 300
                            ),
                            urgency="today",
                            dedupe_key=f"texts:expired:{chat_id}:{cutoff[:10]}",
                        ),
                    )
                except ValueError as e:
                    log.warning("expired signal refused: %s", e)
    _post_cards(co, now)


def _post_cards(co, now: datetime) -> int:
    db = co.db
    rows = _rows(
        db,
        "SELECT action_id, scope, payload FROM engine_action WHERE type='text_reply' AND state='proposed'"
        " AND decision='ask' AND result IS NULL ORDER BY action_id LIMIT 20",
    )
    posted = 0
    for aid, scope, body in rows:
        if posted >= CARDS_PER_TICK:
            break
        from agent_harbor.awareness import attention as A

        person = A.person_for(db, scope)
        if _quiet(db, person, scope, now, getattr(co, "cfg", None)):
            continue
        try:
            p = json.loads(body)
        except (TypeError, ValueError):
            continue
        row = (
            _one(db, "SELECT * FROM text_chat WHERE chat_id=?", (p.get("chat_ref"),))
            if p.get("chat_ref")
            else None
        )
        if row is None or row["needs_reply_since"] is None or row["muted"] or row["spam"]:
            with db.tx() as c:
                c.execute(
                    "UPDATE engine_action SET state='rejected',"
                    " reason='chat answered or closed before the card', updated_at=? WHERE action_id=?",
                    (db.now(), aid),
                )
            continue
        try:
            # round 2 (0118 a): a real card on a chat task (reply_card), not just the checked body
            res = reply_card(
                co,
                person,
                scope,
                to=str(p.get("to") or ""),
                chat=str(p.get("chat") or ""),
                body=str(p.get("body") or ""),
                chat_ref=p.get("chat_ref"),
                caller=row["caller"],
            )
        except Exception as e:  # noqa: BLE001 - M4 broken: the proposal stays, /texts shows it
            log.warning("reply card for action %s not posted: %s", aid, e)
            continue
        if not isinstance(res, Result) or not res.available:
            continue  # M4 not shipped yet: the suggestion waits, /texts lists it
        with db.tx() as c:
            c.execute(
                "UPDATE engine_action SET state=?, result=?, reason=COALESCE(?, reason), updated_at=?"
                " WHERE action_id=?",
                (
                    "proposed" if res.ok else "rejected",
                    json.dumps(
                        {"card": res.data, "text": res.text[:300]},
                        sort_keys=True,
                        ensure_ascii=False,
                        default=str,
                    ),
                    None if res.ok else f"send card refused: {res.text}"[:300],
                    db.now(),
                    aid,
                ),
            )
        posted += 1 if res.ok else 0
    return posted


def _important_chat(db, person: str, scope: str, row, important: set[str]) -> bool:
    if not important:
        return False
    try:
        handles = [str(h) for h in json.loads(row["participants"] or "[]")]
    except (TypeError, ValueError):
        handles = []
    if not handles:
        return False
    marks = ",".join("?" * len(handles))
    names = _rows(
        db,
        f"SELECT handle, contact_name FROM text_handle WHERE person=? AND scope=? AND sender_kind='contact'"
        f" AND handle IN ({marks})",
        (person, scope, *handles),
    )
    return any(_norm(h) in important or (n and _norm(n) in important) for h, n in names)


def attention_signals(co, now) -> list:
    """Attention producer `texts`: the one reply nudge (design 4.5, handoff decision 3)."""
    from agent_harbor.awareness import attention as A

    db = co.db
    now = now if isinstance(now, datetime) else datetime.now(UTC)
    out: list = []
    rows = _rows(
        db,
        "SELECT * FROM text_chat WHERE needs_reply_since IS NOT NULL AND nudged_at IS NULL"
        " AND handled=0 AND muted=0 AND spam=0 ORDER BY needs_reply_since LIMIT 50",
    )
    for row in rows:
        person, scope = row["person"], row["scope"]
        since = _parse(row["needs_reply_since"])
        hours = _setting(db, person, scope, "messages.reply_nudge_h", 3)
        hours = hours if isinstance(hours, int) and not isinstance(hours, bool) and 1 <= hours <= 24 else 3
        if since is None or now - since < timedelta(hours=hours):
            continue
        important = _important_set(_setting(db, person, scope, "messages.important", []))
        if not _important_chat(db, person, scope, row, important):
            continue
        tz = _tz(db, person, scope, getattr(co, "cfg", None))
        if A.quiet_now(db, person, scope, now, tz):
            continue  # never in quiet hours: it waits (nudged_at stays NULL)
        day = now.astimezone(ZoneInfo(tz)).date().isoformat()
        dedupe = f"texts:nudge:{row['chat_id']}:{day}"
        with db.tx() as c:
            c.execute(
                "UPDATE text_chat SET nudged_at=?, updated_at=? WHERE chat_id=?",
                (_iso(now), _iso(now), row["chat_id"]),
            )
            told = c.execute(
                "SELECT 1 FROM signal WHERE person=? AND dedupe_key=?", (person, dedupe)
            ).fetchone()
            sig = (
                c.execute(
                    "SELECT title FROM signal WHERE signal_id=?", (row["needs_reply_signal_id"],)
                ).fetchone()
                if row["needs_reply_signal_id"]
                else None
            )
        if told is not None:
            continue  # one nudge per chat per local day
        local = since.astimezone(ZoneInfo(tz)).strftime("%H:%M")
        about = sig[0] if sig else "A text"
        out.append(
            A.Signal(
                caller=row["caller"],
                scope=scope,
                owner=row["owner"],
                person=person,
                source="texts",
                category=NUDGE_CATEGORY,
                ref=f"chat:{row['chat_id']}",
                title=_one_line(f"{about} (at {local}). Not answered yet.", 300),
                why=f"Answer on your phone, or /texts done {row['chat_id']}.",
                urgency="now",
                dedupe_key=dedupe,
            )
        )
    return out


# ---- /texts and the engine ops ------------------------------------------------------------------------


def _chat_label(db, person: str, scope: str, row) -> str:
    if row["kind"] == "group":
        return json.dumps(str(row["display_name"] or "a group"), ensure_ascii=False)
    try:
        handles = json.loads(row["participants"] or "[]")
    except (TypeError, ValueError):
        handles = []
    h = str(handles[0]) if handles else ""
    r = (
        _one(
            db,
            "SELECT sender_kind, contact_name FROM text_handle WHERE person=? AND scope=? AND handle=?",
            (person, scope, h),
        )
        if h
        else None
    )
    return _sender_display(
        {"handle": h, "sender_kind": r[0] if r else "unknown", "contact_name": r[1] if r else None}
    )


def list_data(db, person: str, scope: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    day_ago = _iso(now - timedelta(hours=24))
    open_rows = _rows(
        db,
        "SELECT * FROM text_chat WHERE person=? AND scope=? AND needs_reply_since IS NOT NULL"
        " ORDER BY needs_reply_since LIMIT 30",
        (person, scope),
    )
    spam = _rows(
        db,
        "SELECT * FROM text_chat WHERE person=? AND scope=? AND spam=1 AND updated_at >= ?"
        " ORDER BY chat_id LIMIT 20",
        (person, scope, day_ago),
    )
    muted = _rows(
        db,
        "SELECT * FROM text_chat WHERE person=? AND scope=? AND muted=1 ORDER BY chat_id LIMIT 30",
        (person, scope),
    )
    suggested = _rows(
        db,
        "SELECT action_id, payload, result FROM engine_action WHERE scope=? AND type='text_reply'"
        " AND state='proposed' ORDER BY action_id DESC LIMIT 10",
        (scope,),
    )

    def item(r) -> dict:
        sig = (
            _one(db, "SELECT title FROM signal WHERE signal_id=?", (r["needs_reply_signal_id"],))
            if r["needs_reply_signal_id"]
            else None
        )
        return {
            "chat": int(r["chat_id"]),
            "who": _chat_label(db, person, scope, r),
            "since": r["needs_reply_since"],
            "about": sig[0] if sig else "",
            "nudged": bool(r["nudged_at"]),
        }

    sugg = []
    for aid, body, res in suggested:
        try:
            p = json.loads(body)
        except (TypeError, ValueError):
            continue
        sugg.append(
            {
                "action": int(aid),
                "chat": p.get("chat_ref"),
                "body": str(p.get("body") or "")[:300],
                "card": bool(res),
            }
        )
    return {
        "needs_reply": [item(r) for r in open_rows],
        "spam_today": [{"chat": int(r["chat_id"]), "who": _chat_label(db, person, scope, r)} for r in spam],
        "muted": [{"chat": int(r["chat_id"]), "who": _chat_label(db, person, scope, r)} for r in muted],
        "suggested": sugg,
    }


def list_text(db, person: str, scope: str, now: datetime | None = None) -> tuple[str, dict]:
    d = list_data(db, person, scope, now)
    lines = []
    if d["needs_reply"]:
        lines.append(f"Texts that need your reply ({len(d['needs_reply'])}):")
        for it in d["needs_reply"]:
            since = str(it["since"] or "")[:16].replace("T", " ")
            lines.append(f"- #{it['chat']} {it['who']}, since {since} UTC: {it['about'] or 'a text'}")
    else:
        lines.append("No texts waiting for your reply.")
    if d["suggested"]:
        lines.append(f"Suggested replies ({len(d['suggested'])}):")
        for s in d["suggested"]:
            state = "card posted" if s["card"] else "waiting for the send card"
            lines.append(f"- #{s['chat']}: {json.dumps(s['body'], ensure_ascii=False)} ({state})")
    if d["spam_today"]:
        who = ", ".join(s["who"] for s in d["spam_today"][:5])
        lines.append(f"Junked spam today ({len(d['spam_today'])}): {who}; blocked on my side.")
    if d["muted"]:
        lines.append("Muted chats: " + ", ".join(f"#{m['chat']} {m['who']}" for m in d["muted"][:10]))
    lines.append("/texts done <n>, /texts mute <n>, /texts unmute <n>, /texts junk <n>, /texts status")
    return "\n".join(lines), d


def status_text(db, person: str, scope: str) -> str:
    from agent_harbor import messages_watch as MW
    from agent_harbor.awareness import switches as SW

    on = SW.enabled(SWITCH)
    read = _setting(db, person, scope, "access.messages.read", "on")
    lines = [f"Texts watcher: switch {'on' if on else 'off'}, reading {read}."]
    jobs = [j for j in MW.jobs(db) if j["scope"] == scope]
    if not jobs:
        lines.append("No watcher job yet.")
    for j in jobs:
        cur = _one(
            db, "SELECT mail_rowid, page_hash, updated_at FROM watch_cursor WHERE job_id=?", (j["job_id"],)
        )
        base = "baseline taken" if cur is not None and cur[0] is not None else "baseline not taken yet"
        acct = str(cur[1] or "").removeprefix("account:") if cur is not None and cur[1] else "not checked yet"
        lines.append(
            f"Job {j['job_id']} {j['status']}, last probe {j['last_run_at'] or '-'}, {base}, account {acct}."
        )
    last = _last_triage_at(db, jobs[0]["owner"] if jobs else person, scope)
    lines.append(f"Last texts triage: {last or 'none yet'}.")
    sms = _setting(db, person, scope, "access.messages.sms", True)
    groups = _setting(db, person, scope, "access.messages.groups", True)
    lines.append(f"Replies: SMS {'on' if sms else 'off'}, groups {'on' if groups else 'off'}.")
    return "\n".join(lines)


def _owned_chat(db, person: str, scope: str, chat_id: int):
    return _one(
        db, "SELECT * FROM text_chat WHERE chat_id=? AND person=? AND scope=?", (chat_id, person, scope)
    )


def change(db, person: str, scope: str, chat_id: int, what: str, *, actor: str) -> tuple[bool, str]:
    """mute | unmute | done | junk | delete on one of his chats (Agent Harbor side only)."""
    row = _owned_chat(db, person, scope, chat_id)
    if row is None:
        return False, f"No text chat #{chat_id} for you."
    label = _chat_label(db, person, scope, row)
    now_iso = db.now()
    with db.tx() as c:
        if what == "unmute":
            c.execute(
                "UPDATE text_chat SET muted=0, spam=0, updated_at=? WHERE chat_id=?", (now_iso, chat_id)
            )
            text = f"Unmuted #{chat_id} {label}: new texts there are triaged again."
        else:
            close_reply(c, person, scope, chat_id, now_iso, handled=1)
            if what == "done":
                text = f"Marked #{chat_id} {label} handled."
            elif what == "mute":
                c.execute("UPDATE text_chat SET muted=1, updated_at=? WHERE chat_id=?", (now_iso, chat_id))
                text = (
                    f"Muted #{chat_id} {label} on my side (your phone is unchanged)."
                    f" /texts unmute {chat_id} undoes it."
                )
            elif what == "junk":
                c.execute(
                    "UPDATE text_chat SET muted=1, spam=1, updated_at=? WHERE chat_id=?", (now_iso, chat_id)
                )
                text = (
                    f"Marked #{chat_id} {label} as junk on my side; I skip it from now on."
                    f" To report it: {IPHONE_SPAM_TAP}."
                )
            elif what == "delete":
                c.execute("UPDATE text_chat SET muted=1, updated_at=? WHERE chat_id=?", (now_iso, chat_id))
                text = (
                    f"I stopped following #{chat_id} {label}. macOS cannot delete a chat for me;"
                    f" to delete it: {IPHONE_DELETE_TAP}."
                )
            else:
                raise ValueError(what)
    db.audit(actor, f"texts.{what}", "ok", entity=f"text_chat:{chat_id}")
    return True, text


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ListArgs(_Args):
    pass


class ChatArgs(_Args):
    chat: int = Field(ge=1, le=10**9, description="The chat number shown in /texts (#n).")


class HandledArgs(ChatArgs):
    junk: bool = Field(default=False, description="He says it is junk / spam.")
    delete: bool = Field(default=False, description="He asked to delete the chat.")


ARGS: dict = {
    "texts_list": ListArgs,
    "text_mute": ChatArgs,
    "text_unmute": ChatArgs,
    "text_mark_handled": HandledArgs,
}


def _refused(text: str):
    from agent_harbor.engine.act import Refused

    return Refused(text)


def engine_op(desk, ctx, op: str, a):
    """texts_* engine ops (reads -> (text, data); changes -> a plan for EngineDesk._perform)."""
    from agent_harbor import profile as PF

    db = desk.db
    person = PF.person_of_scope(db.conn, ctx.scope) or ctx.owner
    if op == "texts_list":
        return list_text(db, person, ctx.scope)
    if op not in ("text_mute", "text_unmute", "text_mark_handled"):
        raise _refused(f"{op} is not a texts operation")
    if _owned_chat(db, person, ctx.scope, a.chat) is None:
        raise _refused(f"no text chat #{a.chat} in this scope")
    what = {"text_mute": "mute", "text_unmute": "unmute"}.get(op) or (
        "junk" if a.junk else "delete" if a.delete else "done"
    )
    key = {"text_mute": "autonomy.mute_chat", "text_mark_handled": "autonomy.mark_handled"}.get(op)
    level = _setting(db, person, ctx.scope, key, "silent") if key else "tell"
    level = level if level in ("silent", "tell") else "silent"

    def run():
        ok, text = change(db, person, ctx.scope, a.chat, what, actor=f"agent:{ctx.caller}")
        if not ok:
            raise _refused(text)
        undo = {"op": "text_unmute", "args": {"chat": a.chat}} if what in ("mute", "junk", "delete") else None
        return text, {"chat": a.chat, "change": what}, undo, f"text_chat:{a.chat}"

    return {
        "payload": {"chat": a.chat, "change": what},
        "decision": "tell" if what in ("junk", "delete") or ctx.origin in ("command", "undo") else level,
        "run": run,
    }
