"""Worker side of the mail actions (task 0103 X1): the ports, the `harbor-mail` subcommands
auth | junk | unjunk | block | unblock | unsubscribe | delete | pending, and the `mail_auth`
preview. The rules and the ledger live in agent_harbor.mail_actions (coordinator-safe).

Run by tools/mail/bin/harbor-mail with the app venv's Python from a worker-started session (Full
Disk Access for the Mail store). It has no database: every ledger row goes to the coordinator
through the engine op of the same name (HARBOR_ENGINE_URL + HARBOR_ENGINE_TICKET, loopback, 15 s
timeout), which records it with the task's person, scope, caller and owner and posts the [Undo]
line. Without a ticket the action still runs and the JSON says it was not recorded.

The helper (harbor-mac 1.5, package H1) is called through the existing invoker
(worker/engine_email.HarborMac) as
    harbor-mac mail junk   --input -   {"message-id": ID, "account": A}
    harbor-mac mail unjunk --input -   {"message-id": ID, "account": A}
    harbor-mac mail block  --input -   {"address": ADDR}   (the helper names the rule)
    harbor-mac mail unblock --input -  {"address": ADDR}
    harbor-mac mail delete --approval APPROVAL --input -   {"message-id": ID, "account": A}
    (keys = the helper's option names, mail_actions.helper_input; integration 0117)
(Message-IDs without angle brackets). Before any call the installed version is read from the
binary's Info.plist without running it (awareness/list_routing.helper_version); below 1.5.0 the
answer is exit 3 `helper_too_old` with no call (F1 records `needs_setup`, F2 reruns after the
swap).

Exit codes: 0 ok, 2 usage, 3 not set up (helper_too_old / not_installed / not_authorized), 4
refused (switch off, no approval, rule), 5 timeout, 6 not found, 7 other failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from agent_harbor import mail_actions as MA

APP = Path.home() / "agent-harbor"
ENGINE_PATH = "/engine/v1/call"
ENGINE_HEADER = "X-Harbor-Engine-Ticket"
ENGINE_TIMEOUT_S = 15.0
DEFAULT_SCOPE = "personal:owner"


class WorkerPorts:
    """The worker's real ports. Every external call has a timeout."""

    def __init__(self, env=None, http=None):
        from agent_harbor.connectors import mail_headers as MH
        from agent_harbor.connectors import mail_store as MS
        from agent_harbor.engine import probe_mail as P

        env = os.environ if env is None else env
        home = Path(env.get("HARBOR_HOME") or APP)
        self.allowlist = Path(env.get("HARBOR_MAIL_ALLOWLIST") or home / "config" / P.ALLOWLIST_FILE)
        self.mail_root = Path(env.get("HARBOR_MAIL_ROOT") or MS.DEFAULT_MAIL_ROOT)
        self.helper_path = Path(env.get("HARBOR_MAC_BIN") or home / "libexec" / "harbor-mac")
        self.http = http or MH.OneClickClient()
        self._MH, self._P = MH, P

    def _accounts(self, account: str) -> list[str]:
        enabled, accounts = self._P.read_allowlist(self.allowlist)
        if not enabled:
            raise self._MH.HeaderLookupError("not_set_up", "mail allowlist not enabled (setup session)")
        if account and account in accounts:
            return [account]
        return sorted(accounts)

    def _providers(self) -> dict:
        try:
            data = json.loads(self.allowlist.read_text())
        except (OSError, ValueError):
            return {}
        p = data.get("providers") if isinstance(data, dict) else None
        return (
            {k: v for k, v in p.items() if isinstance(k, str) and v in self._MH.PROVIDERS}
            if isinstance(p, dict)
            else {}
        )

    def lookup(self, account: str, message_id: str, want_html_link: bool = False) -> dict:
        return self._MH.lookup(
            self._accounts(account),
            message_id,
            mail_root=self.mail_root,
            owner_addresses=self._P.read_owner_addresses(self.allowlist),
            providers=self._providers(),
            want_html_link=want_html_link,
        )

    def contacts_has(self, address: str) -> bool | None:
        from agent_harbor.connectors import contacts_store as CS

        if not address:
            return False
        try:
            return bool(CS.who(address))
        except CS.ContactsError:
            return None

    def helper(self, cmd: str, params: dict, approval: str | None = None) -> tuple[int, dict]:
        from agent_harbor.awareness.list_routing import helper_version
        from agent_harbor.worker.engine_email import HarborMac

        if not self.helper_path.is_file():
            return 3, {"ok": False, "error": "not_installed", "service": "mail"}
        v = helper_version(self.helper_path)
        if v is None or v < MA.HELPER_MIN:
            return 3, {
                "ok": False,
                "error": "helper_too_old",
                "service": "mail",
                "message": "mail junk/block/delete need harbor-mac 1.5.0 (the morning setup session)",
            }
        res = HarborMac(self.helper_path).call(
            "mail", cmd, params, extra=["--approval", approval] if approval else None
        )
        return res.code, res.data

    def browser_open(self, person: str, scope: str, url: str, throwaway: bool = True):
        """The unsubscribe browser fallback (task 0110 B2): a throwaway profile, through the
        browser gates, at most one confirm click; anything more stops and says so
        (browser/unsubscribe.py). ok = the page confirmed the unsubscribe."""
        from agent_harbor.browser import unsubscribe as BU

        try:
            return BU.run(person, scope, url, task_id=None, timeout_s=30)
        except Exception as e:  # noqa: BLE001 - the browser not being there is the no-op line
            from agent_harbor.awareness._contract import Result

            return Result(False, f"browser: {type(e).__name__}", {}, False)

    def card(self, mail: dict) -> dict:
        """The normal approval card of `harbor-mail send`: the session asks with this exact mail."""
        return {
            "tool": "ask_owner",
            "kind": "approval",
            "mail": mail,
            "then": "harbor-mail send --approval ask-<n> --input - (with this exact JSON)",
        }


# ---- the coordinator (engine API) ------------------------------------------------------------------


def engine_call(op: str, args: dict, env=None) -> tuple[int, dict] | None:
    """POST one engine op with the session's ticket. None = no engine in this session."""
    env = os.environ if env is None else env
    url, ticket = env.get("HARBOR_ENGINE_URL", ""), env.get("HARBOR_ENGINE_TICKET", "")
    if not url or not ticket:
        return None
    import uuid

    body = {"op": op, "args": args, "request_id": "harbor-mail:" + uuid.uuid4().hex}
    req = urllib.request.Request(
        url.rstrip("/") + ENGINE_PATH,
        data=json.dumps(body).encode(),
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


def write_ask(ask: dict, env=None) -> str | None:
    """The coordinator's approval question, through the run's Ask file (as the engine tool does)."""
    from agent_harbor.ask import check_request

    env = os.environ if env is None else env
    path = env.get("HARBOR_ASK_FILE", "")
    if not path:
        return "no Ask in this kind of session"
    if os.path.exists(path):
        return "a question was already asked in this run"
    kind = ask.get("kind", "approval")
    action = ask.get("action") if kind == "approval" else None
    reason = check_request(str(ask.get("question") or ""), [], False, kind, action)
    if reason:
        return reason
    body = {
        "question": ask["question"],
        "options": [],
        "allow_free_text": False,
        "kind": kind,
        "why": ask.get("why"),
        "action": action,
    }
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(body, ensure_ascii=False).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return None


def _scope(env) -> tuple[str, str]:
    scope = env.get("HARBOR_SCOPE") or DEFAULT_SCOPE
    person = scope.split(":", 1)[1] if ":" in scope else "owner"
    return person, scope


def _record(op: str, args: dict, res: MA.Result, env) -> dict:
    """Hand the report to the coordinator; returns what to add to the JSON output."""
    rep = res.data.get("report")
    if not rep:
        return {}
    out = engine_call(op, {**args, "report": rep}, env)
    if out is None:
        return {"recorded": False, "note": "no engine ticket in this session: not in the ledger"}
    status, body = out
    got = {"recorded": status == 200 and body.get("status") == "ok", "coordinator": body.get("text")}
    if body.get("status") == "needs_approval" and isinstance(body.get("ask"), dict):
        got["_ask"] = body["ask"]
    return got


def _ask_block(addr: str, ask: dict | None, env) -> dict:
    """Post the coordinator's approval question for blocking a known sender (review r1
    should-fix 6). Without an ask yet, asks the coordinator for it (mail_block, no report)."""
    if ask is None:
        out = engine_call("mail_block", {"address": addr}, env)
        if out is None:
            return {"block_ask": False, "note": "no engine here: ask Owner before blocking " + addr}
        body = out[1]
        if body.get("status") != "needs_approval" or not isinstance(body.get("ask"), dict):
            return {"block_ask": False, "coordinator_block": body.get("text")}
        ask = body["ask"]
    why_not = write_ask(ask, env)
    if why_not is not None:
        return {"block_ask": False, "note": f"Could not ask: {why_not}"}
    return {
        "block_ask": True,
        "message": (
            f"I posted an Ask to Owner before blocking {addr}. End your turn now; when resumed"
            f" APPROVED, run harbor-mail block --address {addr}."
        ),
    }


def drain(ports, person: str, scope: str, env) -> list[dict]:
    """Run the helper work the coordinator queued ([Undo], triage, model calls) and report it.
    The regular mail run drains the same queue without a session (mail_actions.run_queued)."""
    out = engine_call("mail_block_list", {"queued": True}, env)
    if out is None or out[0] != 200:
        return []
    done = []
    for q in (out[1].get("data") or {}).get("queued") or []:
        got = MA.run_one(ports, person, scope, q)
        if got is None:
            continue
        op, args, res = got
        qid, act = int(q.get("action_id") or 0), q.get("action")
        if res.data.get("needs_setup"):
            done.append({"queued_id": qid, "action": act, "outcome": "helper_too_old"})
            continue  # stays queued: it runs after the helper swap
        done.append({"queued_id": qid, "action": act, **_record(op, args, res, env)})
    return done


def _exit(res: MA.Result) -> int:
    d = res.data
    if res.ok and not d.get("needs_setup"):
        return 0
    if d.get("needs_setup"):
        return 3
    if d.get("error") == "not_found" or str(d.get("error") or "").startswith("not_found"):
        return 6
    if d.get("error") in ("timeout",):
        return 5
    if d.get("error") in ("off", "needs_approval", "refused", "bad_address") or d.get("needs_browser"):
        return 4
    return 7


def main(argv: list[str] | None = None, *, env=None, ports=None) -> int:
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(prog="harbor-mail")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("auth", "junk", "unjunk", "unsubscribe"):
        p = sub.add_parser(name)
        p.add_argument("--message-id", required=True)
        p.add_argument("--account", default="")
    for name in ("block", "unblock"):
        sub.add_parser(name).add_argument("--address", required=True)
    d = sub.add_parser("delete")
    d.add_argument("--message-id", required=True)
    d.add_argument("--account", default="")
    d.add_argument("--approval", default=None)
    sub.add_parser("pending")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    person, scope = _scope(env)
    why = MA.off_reason()
    if why and a.cmd != "auth":
        return _print({"ok": False, "error": "off", "message": why}, 4)
    ports = ports or WorkerPorts(env)
    if a.cmd != "auth":
        drained = drain(ports, person, scope, env)
    else:
        drained = []
    if a.cmd == "pending":
        return _print({"ok": True, "drained": drained}, 0)
    if a.cmd == "auth":
        res = MA.auth(None, person, scope, account=a.account, message_id=a.message_id, ports=ports)
        out = {
            "ok": res.ok,
            "untrusted": True,
            "text": res.text,
            **{k: v for k, v in res.data.items() if k != "report"},
        }
        return _print(out, 0 if res.ok else _exit(res))
    if a.cmd == "delete":
        return _delete(a, person, scope, ports, env, drained)
    if a.cmd in ("block", "unblock"):
        fn = MA.block if a.cmd == "block" else MA.unblock
        res = fn(None, person, scope, address=a.address, ports=ports)
        args = {"address": MA.norm_address(a.address)}
    else:
        fn = {"junk": MA.junk, "unjunk": MA.unjunk, "unsubscribe": MA.unsubscribe}[a.cmd]
        res = fn(None, person, scope, account=a.account, message_id=a.message_id, ports=ports)
        args = {"message_id": MA.bare_id(a.message_id), "account": a.account}
    extra = _record("mail_" + a.cmd, args, res, env)
    held = extra.pop("_ask", None)
    if a.cmd == "block" and held is not None:
        # a held (maybe spoofed) sender: the coordinator wants his OK first. Take the Mail rule
        # back off, then ask.
        _helper_undo = MA.unblock(None, person, scope, address=a.address, ports=ports)
        extra.update(_ask_block(MA.norm_address(a.address), held, env), rolled_back=_helper_undo.ok)
        res = MA.Result(False, "Not blocked yet: it needs Owner's OK.", {"error": "needs_approval"})
    elif a.cmd == "unsubscribe" and res.data.get("block_needs_ok"):
        extra.update(_ask_block(res.data["block_needs_ok"], None, env))
    out = {
        "ok": res.ok,
        "text": res.text,
        **{k: v for k, v in res.data.items() if k not in ("report", "ledger")},
        **extra,
    }
    if drained:
        out["drained"] = drained
    return _print(out, _exit(res))


def _delete(a, person, scope, ports, env, drained) -> int:
    mid = MA.bare_id(a.message_id)
    args = {"message_id": mid, "account": a.account}
    approval, queued_id = a.approval, None
    if not approval:
        out = engine_call("mail_delete", args, env)
        if out is None:
            return _print(
                {
                    "ok": False,
                    "error": "needs_approval",
                    "message": "deleting an email always needs Owner's approval; no engine here",
                },
                4,
            )
        status, body = out
        if body.get("status") == "needs_approval" and isinstance(body.get("ask"), dict):
            why_not = write_ask(body["ask"], env)
            msg = (
                (
                    "I posted the approval to Owner. End your turn now; when resumed APPROVED,"
                    " run the same harbor-mail delete command again."
                )
                if why_not is None
                else f"Could not ask: {why_not}"
            )
            return _print({"ok": False, "error": "needs_approval", "message": msg}, 4)
        if body.get("status") != "ok":
            return _print({"ok": False, "error": "refused", "message": body.get("text")}, 4)
        approval = (body.get("data") or {}).get("approval_id")
        queued_id = (body.get("data") or {}).get("queued_id")
    res = MA.delete(
        None,
        person,
        scope,
        account=a.account,
        message_id=mid,
        approval=approval,
        ports=ports,
        queued_id=queued_id,
    )
    extra = _record("mail_delete", args, res, env) if queued_id else {}
    out = {"ok": res.ok, "text": res.text, **{k: v for k, v in res.data.items() if k != "report"}, **extra}
    return _print(out, _exit(res))


def _print(obj: dict, code: int) -> int:
    print(json.dumps(obj, ensure_ascii=False, default=str))
    return code


# ---- preview ---------------------------------------------------------------------------------------


def preview_run(cfg, eng: dict, tick=lambda: True, ports=None) -> dict:
    """mail_auth --message-id <id>: the verdict and its reasons; no action, no model, no ledger."""
    args = eng.get("args") or {}
    mid = str(args.get("message_id") or "")
    if not mid:
        return {"text": "mail_auth preview: --message-id is required", "model_run": False}
    person, scope = str(eng.get("person") or "owner"), str(eng.get("scope") or DEFAULT_SCOPE)
    try:
        ports = ports or WorkerPorts()
    except Exception as e:  # noqa: BLE001
        return {"text": f"mail_auth preview: cannot read mail here ({type(e).__name__})", "model_run": False}
    res = MA.auth(None, person, scope, account=str(args.get("account") or ""), message_id=mid, ports=ports)
    if not res.ok:
        return {"text": f"mail_auth preview: {res.text}", "model_run": False}
    lines = [f"verdict: {res.data['verdict']}", f"sender domain: {res.data.get('sender_domain')}"]
    lines += [f"- {r}" for r in res.data.get("reasons") or []]
    lines.append("no action taken")
    return {"text": "\n".join(lines), "model_run": False}


if __name__ == "__main__":
    sys.exit(main())
