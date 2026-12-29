"""Worker side of sending texts (task 0109 M4): `harbor-messages propose | hash | send | status`
(the design notes-5.6). The rules live in agent_harbor.messages_send
(coordinator-safe); the card in agent_harbor.messages_card.

Run by tools/messages/bin/harbor-messages with the app venv's Python from a worker-started session
(Full Disk Access for chat.db and Contacts). It has no database: every check and record goes to the
coordinator through the engine op `text_send` (HARBOR_ENGINE_URL + HARBOR_ENGINE_TICKET, loopback,
15 s). Without a ticket nothing is sent (fail closed).

    propose (--to NAME|NUMBER|EMAIL | --chat GUID) [--service S] (--body TEXT | --body-file -)
        Contacts resolve a name to one handle (phones on the last 10 digits, emails exactly). More
        than one: an Ask question with the options (end the turn). Not in Contacts: a typed number
        or address, allowed with a warning line on the card. Short codes: refused. The service is
        the last chat's with that handle, else iMessage. The coordinator checks it (phase propose),
        then the Ask approval card is written to the run's ask file: the session ends its turn.
    hash --input -     the payload hash the approval binds (harbor_mac.messages_hash).
    send --approval ask-<n>   (review r2: the coordinator gives the approved text; the older
        `--input -` with {"to"|"chat", "service", "body"} still works and must match the card)
        coordinator check (phase check), then `harbor-mac messages send --approval X --input -`
        (helper below 1.5 or without the Messages grant: exit 3 = needs_setup, nothing sent), then
        the post-send check: chat.db for up to 30 s (connectors/messages_sent.find_sent, matched by
        the body's sha256), then the report (phase report).
    status             `harbor-mac messages status` (accounts) and the chat.db gate.

Exit codes: 0 ok, 2 usage, 3 not set up (helper_too_old / not authorized / no engine), 4 refused,
5 outcome unknown or timeout, 6 not found, 7 other failure (a wrong chat included).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from agent_harbor import harbor_mac as HM
from agent_harbor import messages_card as MC
from agent_harbor.ask import MAX_OPTION, MAX_OPTIONS, check_request

APP = Path.home() / "agent-harbor"
ENGINE_PATH = "/engine/v1/call"
ENGINE_HEADER = "X-Harbor-Engine-Ticket"
ENGINE_TIMEOUT_S = 15.0
DEFAULT_SCOPE = "personal:owner"
OP = "text_send"
_ADDRESSY = re.compile(r"^[+\d\s().-]{3,30}$")


class WorkerPorts:
    """The worker's real ports (Contacts, chat.db, the helper, the coordinator). Every external
    call has a timeout. Tests replace this object."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.env = env
        home = Path(env.get("HARBOR_HOME") or APP)
        self.helper_path = Path(env.get("HARBOR_MAC_BIN") or home / "libexec" / "harbor-mac")
        self.allowlist = Path(env.get("HARBOR_MAIL_ALLOWLIST") or home / "config" / "mail-allowlist.json")
        self.post_wait_s = 30.0

    # Contacts (read-only store reader, child process with a timeout)
    def contacts_search(self, query: str) -> list[dict]:
        from agent_harbor.connectors import contacts_store as CS

        return CS.search(query, limit=10)

    def contacts_get(self, cid: str) -> dict | None:
        from agent_harbor.connectors import contacts_store as CS

        return CS.get(cid)

    def contacts_who(self, value: str) -> list[dict]:
        from agent_harbor.connectors import contacts_store as CS

        return CS.who(value)

    def own_addresses(self) -> list[str]:
        from agent_harbor.engine import probe_mail as P

        return [a.lower() for a in P.read_owner_addresses(self.allowlist)]

    # chat.db (M1's reader rules)
    def chat_info(self, person: str, scope: str, chat: str) -> dict:
        from agent_harbor.connectors import messages_sent as MSENT

        return MSENT.chat_info(person, scope, chat).data

    def last_service(self, person: str, scope: str, handle: str) -> str | None:
        from agent_harbor.connectors import messages_sent as MSENT

        try:
            return MSENT.last_service(person, scope, handle).data.get("service")
        except Exception:  # noqa: BLE001 - no history is the iMessage default, never a failure
            return None

    def find_sent(self, person: str, scope: str, p: dict, since: float) -> dict:
        from agent_harbor.connectors import messages_sent as MSENT

        return MSENT.find_sent(
            person,
            scope,
            to=p.get("to") or "",
            chat=p.get("chat") or "",
            body=p["body"],
            since=since,
            wait_s=self.post_wait_s,
        ).data

    # the helper (harbor-mac 1.5; the invoker answers exit 3 helper_too_old below 1.5, never runs it)
    def helper(self, cmd: str, params: dict, approval: str | None = None) -> tuple[int, dict]:
        from agent_harbor.worker.engine_email import HarborMac

        res = HarborMac(self.helper_path).call(
            "messages", cmd, params, extra=["--approval", approval] if approval else None
        )
        return res.code, res.data

    # the coordinator
    def engine(self, args: dict) -> tuple[int, dict] | None:
        return engine_call(OP, args, self.env)

    def write_ask(self, body: dict) -> str | None:
        return write_ask(body, self.env)


def engine_call(op: str, args: dict, env=None) -> tuple[int, dict] | None:
    """POST one engine op with the session's ticket. None = no engine in this session."""
    env = os.environ if env is None else env
    url, ticket = env.get("HARBOR_ENGINE_URL", ""), env.get("HARBOR_ENGINE_TICKET", "")
    if not url or not ticket:
        return None
    import uuid

    body = {"op": op, "args": args, "request_id": "harbor-messages:" + uuid.uuid4().hex}
    req = urllib.request.Request(
        url.rstrip("/") + ENGINE_PATH,
        data=json.dumps(body, ensure_ascii=False).encode(),
        method="POST",
        headers={"Content-Type": "application/json", ENGINE_HEADER: ticket},
    )
    try:
        with urllib.request.urlopen(req, timeout=ENGINE_TIMEOUT_S) as r:  # noqa: S310 - loopback URL
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"status": "refused", "text": f"coordinator answered {e.code}"}
    except (OSError, ValueError) as e:
        return 0, {"status": "refused", "text": f"coordinator unreachable ({type(e).__name__})"}


def write_ask(body: dict, env=None) -> str | None:
    """An Ask question or approval through the run's ask file (as the engine tool does). The
    coordinator re-checks everything when the run reports."""
    env = os.environ if env is None else env
    path = env.get("HARBOR_ASK_FILE", "")
    if not path:
        return "no Ask in this kind of session"
    if os.path.exists(path):
        return "a question was already asked in this run"
    kind = body.get("kind", "question")
    options = list(body.get("options") or [])
    free = bool(body.get("allow_free_text", False)) and kind == "question"
    reason = check_request(str(body.get("question") or ""), options, free, kind, body.get("action"))
    if reason:
        return reason
    out = {
        k: body[k]
        for k in ("question", "kind", "why", "action", MC.KEY, "tracker_items")
        if body.get(k) is not None
    }
    out.update(options=options if kind == "question" else [], allow_free_text=free)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(out, ensure_ascii=False).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return None


# ---- recipient resolution (design 3.4, 5.2 step 1, 5.3; handoff decision 3) ------------------------


class Stop(Exception):
    def __init__(self, code: int, data: dict):
        super().__init__(data.get("message") or data.get("error"))
        self.code, self.data = code, data


def _refuse(error: str, message: str, code: int = 4) -> Stop:
    return Stop(code, {"ok": False, "error": error, "message": message})


def _looks_like_handle(s: str) -> bool:
    return "@" in s or bool(_ADDRESSY.fullmatch(s) and sum(ch.isdigit() for ch in s) >= 3)


def normalize(raw: str) -> str:
    from agent_harbor.connectors import messages_store as MS

    return MS.normalize_handle(raw)


def _candidates(ports, name: str) -> list[dict]:
    """Every phone and email of every contact matching `name`: [{name, label, handle}]."""
    out, seen = [], set()
    for short in ports.contacts_search(name)[:10]:
        full = ports.contacts_get(short["id"]) or {}
        who = short.get("name") or full.get("name") or name
        phones = full.get("phones") or [{"number": x, "label": None} for x in short.get("phones") or []]
        emails = full.get("emails") or [{"address": x, "label": None} for x in short.get("emails") or []]
        for ph in phones:
            h = normalize(ph.get("number") or "")
            if HM.is_e164(h) and h not in seen:
                seen.add(h)
                out.append({"name": who, "label": ph.get("label"), "handle": h})
        for em in emails:
            h = (em.get("address") or "").strip().lower()
            if HM.is_email(h) and h not in seen:
                seen.add(h)
                out.append({"name": who, "label": em.get("label"), "handle": h})
    return out


def _option(c: dict) -> str:
    label = f" ({c['label']})" if c.get("label") else ""
    text = f"{c['name']}{label} {MC.pretty_handle(c['handle'])}"
    if len(text) > MAX_OPTION:
        text = f"{c['name'][: MAX_OPTION - len(c['handle']) - 2]} {c['handle']}"
    return text[:MAX_OPTION]


def resolve(ports, person: str, scope: str, to: str) -> dict:
    """{to, name, match} for one recipient, or raises Stop (refused / asked)."""
    to = (to or "").strip()
    if not to:
        raise _refuse("usage", "say who: a contact name, a number or an email", 2)
    if _looks_like_handle(to):
        if "@" not in to and not to.startswith("+") and HM.is_short_code(to):
            raise _refuse(
                "recipient_short_code", "short codes are never texted (no replies to STOP, YES or codes)"
            )
        h = to.strip().lower() if "@" in to else normalize(to)
        if not (HM.is_e164(h) or HM.is_email(h)):
            raise _refuse("usage", "that is not a phone number (+ country code) or an email address", 2)
        if h in ports.own_addresses():
            return {"to": h, "name": None, "match": "own"}
        try:
            who = ports.contacts_who(h)
        except Exception:  # noqa: BLE001 - Contacts unreadable: treated as typed (warning line)
            who = []
        if who:
            return {"to": h, "name": who[0].get("name"), "match": "contact"}
        return {"to": h, "name": None, "match": "typed"}
    try:
        cands = _candidates(ports, to)
    except Exception as e:  # noqa: BLE001 - say what failed; never guess a number
        raise _refuse("contacts_unavailable", f"Contacts could not be read ({type(e).__name__})", 7) from None
    if not cands:
        raise _refuse(
            "not_in_contacts",
            f"no contact matches {to!r}; give the number or email (the card will carry a warning) or add "
            "the contact first (harbor-contacts-edit)",
            6,
        )
    if len(cands) == 1:
        c = cands[0]
        return {"to": c["handle"], "name": c["name"], "match": "contact"}
    if len(cands) > MAX_OPTIONS:
        listed = "; ".join(_option(c) for c in cands[:10])
        raise _refuse(
            "ambiguous", f"{len(cands)} numbers or addresses match {to!r}; give the number ({listed})"
        )
    options = []
    for c in cands:
        o = _option(c)
        while o in options:
            o = o[: MAX_OPTION - 1] + "*"
        options.append(o)
    ask = {
        "kind": "question",
        "question": f'Which number or address for "{to[:60]}"?',
        "options": options,
        "allow_free_text": False,
        "why": "More than one matches in your Contacts; I will not guess.",
    }
    why_not = ports.write_ask(ask)
    if why_not:
        raise _refuse("ambiguous", f"more than one match ({'; '.join(options)}); could not ask: {why_not}")
    raise Stop(
        0,
        {
            "ok": False,
            "asked": True,
            "options": options,
            "message": "I posted the question to Owner. End your turn now; when resumed, run "
            "harbor-messages propose again with --to <the number or address he picked>.",
        },
    )


# ---- commands ---------------------------------------------------------------------------------------


def _scope(env) -> tuple[str, str]:
    scope = env.get("HARBOR_SCOPE") or DEFAULT_SCOPE
    person = scope.split(":", 1)[1] if ":" in scope else "owner"
    return person, scope


def _body(args, stdin) -> str:
    if args.body is not None:
        return args.body
    if args.body_file == "-":
        return stdin.read()
    if args.body_file:
        return Path(args.body_file).read_text(encoding="utf-8")
    raise _refuse("usage", "give --body TEXT or --body-file - (the exact text)", 2)


def _engine_ok(res, what: str) -> dict:
    if res is None:
        raise _refuse(
            "no_engine", f"{what} needs the coordinator (chat sessions on the mini only); nothing sent", 3
        )
    status, body = res
    if status != 200 or body.get("status") != "ok":
        raise _refuse("refused", str(body.get("text") or f"coordinator answered {status}"))
    return body


def cmd_propose(args, ports, person: str, scope: str, stdin) -> dict:
    body = _body(args, stdin)
    if args.chat:
        try:
            info = ports.chat_info(person, scope, args.chat)
        except Exception as e:  # noqa: BLE001
            raise _refuse("chat_unreadable", f"Messages could not be read ({type(e).__name__})", 7) from None
        if not info.get("exists") or not info.get("group"):
            raise _refuse("not_found", "no such group chat in Messages", 6)
        if int(info.get("from_me") or 0) < 1:
            raise _refuse("refused", "only a group where Owner has written before can get a text")
        msg = {
            "chat": args.chat,
            "service": args.service or info.get("service") or "iMessage",
            "body": body,
            "name": info.get("name"),
            "participants": info.get("participants") or [],
        }
    else:
        r = resolve(ports, person, scope, args.to)
        service = args.service or ports.last_service(person, scope, r["to"]) or "iMessage"
        msg = {"to": r["to"], "service": service, "body": body, "name": r["name"], "match": r["match"]}
    try:  # the helper's own rules first (fast, exact errors)
        HM.messages_payload(to=msg.get("to", ""), chat=msg.get("chat", ""), service=msg["service"], body=body)
    except HM.PayloadError as e:
        raise _refuse(e.error, str(e), 4 if e.kind == "refused" else 2) from None
    msg = {k: v for k, v in msg.items() if v not in (None, "", [])}
    res = _engine_ok(ports.engine({"phase": "propose", **msg}), "a text card")
    data = res.get("data") or {}
    ask = data.get("ask")
    if not isinstance(ask, dict):
        raise _refuse("refused", "the coordinator gave no card")
    if args.why:
        ask["why"] = args.why[:300]
    if args.item:
        ask["tracker_items"] = list(dict.fromkeys(args.item))[:5]  # shown on the card; coordinator checks
    why_not = ports.write_ask(ask)
    if why_not:
        raise _refuse("not_asked", f"the card could not be posted: {why_not}")
    t = data.get("message") or {}
    out = {
        "ok": True,
        "card": True,
        "payload_hash": data.get("payload_hash"),
        "to": t.get("to") or t.get("chat"),
        "service": t.get("service"),
        "message": "The card is posted to Owner. End your turn now; when he taps Send you are resumed "
        "with the exact harbor-messages send command.",
    }
    if t.get("warning"):
        out["warning"] = MC.warning_line(t)
    return out


def _read_input(stdin) -> dict:
    try:
        d = json.loads(stdin.read() or "{}")
    except ValueError:
        raise _refuse("usage", "the input must be JSON {to|chat, service, body}", 2) from None
    if not isinstance(d, dict) or set(d) - {"to", "chat", "service", "body"}:
        raise _refuse("usage", "the input takes only to (or chat), service and body", 2)
    return d


def _payload(d: dict) -> dict:
    try:
        return HM.messages_payload(
            to=d.get("to") or "",
            chat=d.get("chat") or "",
            service=d.get("service") or "",
            body=d.get("body") if isinstance(d.get("body"), str) else "",
        )
    except HM.PayloadError as e:
        raise _refuse(e.error, str(e), 4 if e.kind == "refused" else 2) from None


def cmd_hash(args, ports, person, scope, stdin) -> dict:
    p = _payload(_read_input(stdin))
    return {"ok": True, "action": HM.MESSAGES_SEND, "payload_hash": HM.payload_hash(p)}


def send(ports, person: str, scope: str, approval: str, p: dict | None = None) -> tuple[int, dict]:
    """The approved send: coordinator check, helper, post-send check, report. Usable without a
    session too (M2's executor path): (exit code, JSON). With `p` None (review r2 should-fix 8)
    the coordinator answers the check with the approved card's own text, and that is what the
    helper gets: no model copies the body."""
    if p is None:
        res = _engine_ok(ports.engine({"phase": "check", "approval": approval}), "sending a text")
        got = (res.get("data") or {}).get("input")
        if not isinstance(got, dict):
            raise _refuse("refused", "the coordinator gave no approved text")
        p = _payload(got)
        fields = {k: p[k] for k in ("to", "chat", "service", "body") if p.get(k)}
    else:
        fields = {k: p[k] for k in ("to", "chat", "service", "body") if p.get(k)}
        _engine_ok(ports.engine({"phase": "check", "approval": approval, **fields}), "sending a text")
    started = time.time()
    code, data = ports.helper("send", MC.helper_input(p), approval)
    check = {"state": "skipped"}
    if code == 0:
        try:
            got = ports.find_sent(person, scope, p, started)
            check = {
                k: got.get(k)
                for k in ("state", "guid", "chat_guid", "handle", "at")
                if got.get(k) is not None
            }
        except Exception as e:  # noqa: BLE001 - not confirmed = outcome_unknown, never a retry
            check = {"state": "none"}
            data = {**data, "check_error": type(e).__name__}
    report = {
        "helper_code": int(code),
        "error": (str(data.get("error"))[:80] if data.get("error") else None),
        "check": check,
    }
    res = ports.engine({"phase": "report", "approval": approval, **fields, "report": report})
    body = (res[1] if res else {}) or {}
    rec = body.get("data") or {}
    out = {
        "ok": rec.get("outcome") == "sent",
        "outcome": rec.get("outcome") or ("needs_setup" if code == 3 else "unknown"),
        "message": body.get("text") or data.get("message") or data.get("error"),
        "recorded": bool(res and res[0] == 200 and body.get("status") == "ok"),
    }
    if code == 3:
        out.update(error=data.get("error") or "not_set_up", needs_setup=True)
        if data.get("installed"):
            out.update(installed=data.get("installed"), needs=data.get("needs"))
        return 3, out
    exit_for = {"sent": 0, "outcome_unknown": 5, "refused": 4, "needs_setup": 3}
    if code in (2, 4) and not out["recorded"]:
        out["error"] = data.get("error")
        return 4, out
    return exit_for.get(out["outcome"], 7), out


def cmd_send(args, ports, person, scope, stdin) -> tuple[int, dict]:
    if not args.approval:
        raise _refuse(
            "needs_approval", "a text is sent only with Owner's tap on the card (--approval ask-<n>)"
        )
    # --input - is optional and kept for older resume prompts; without it the approved card's
    # own text is sent (review r2 should-fix 8)
    p = _payload(_read_input(stdin)) if args.input == "-" else None
    return send(ports, person, scope, args.approval, p)


def cmd_status(args, ports, person, scope, stdin) -> tuple[int, dict]:
    from agent_harbor.connectors import messages_store as MS

    code, data = ports.helper("status", {})
    out = {"ok": code == 0, "helper": data, "chat_db_checked": MS.gate_passed() is not None}
    return (0 if code == 0 else 3 if code == 3 else 7), out


COMMANDS = {"propose": cmd_propose, "hash": cmd_hash, "send": cmd_send, "status": cmd_status}


def main(argv: list[str] | None = None, *, env=None, ports=None, stdin=None, stdout=None) -> int:
    env = os.environ if env is None else env
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="harbor-messages")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--to")
    who.add_argument("--chat")
    p.add_argument("--service", choices=list(HM.SERVICES))
    b = p.add_mutually_exclusive_group(required=True)
    b.add_argument("--body")
    b.add_argument("--body-file")
    p.add_argument("--why")
    p.add_argument("--item", type=int, action="append", help="a tracked action this text is for")
    for name in ("hash", "send"):
        q = sub.add_parser(name)
        q.add_argument("--input", required=(name == "hash"), choices=["-"])
        if name == "send":
            q.add_argument("--approval")
    sub.add_parser("status")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    ports = ports or WorkerPorts(env)
    person, scope = _scope(env)
    try:
        res = COMMANDS[args.cmd](args, ports, person, scope, stdin)
        code, out = res if isinstance(res, tuple) else (0, res)
    except Stop as s:
        code, out = s.code, s.data
    stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
