"""Review r2b fixes (task 0118, night round 2, final pass; the design notes "0118 r2b").

Diff A (texts): should-fix 1 ("own" only from his addresses), should-fix 2 (an approval is used
only by its own task), minor 1 (the approved text is not stored in engine_action.result), minor 2
(a cancelled card gets one line in its topic and loses its buttons), minor 3 (revoke by settings
scope). Diff B: minor 1 (Tailscale env), minor 3 (preview person/scope mismatch), minor 4 (a
school-year token only when plausible). Offline: the Harness coordinator and fakes only.
"""

from __future__ import annotations

import json
from datetime import date

from phase1_helpers import Harness
from test_ask_tool import parked_task, the_ask
from test_awareness_p1 import fake_kind  # noqa: F401 - fixture
from test_f1_failures import _person
from test_messages_send_m4 import (
    ANDY,
    BODY,
    P_,
    SCOPE,
    _on,  # noqa: F401 - the switches fixture (autouse)
    approved_text,
    ctx_for,
    now_harness,
    text_ask,
)

from agent_harbor import messages_send as M
from agent_harbor import school_discovery as D
from agent_harbor import tailscale_cli as TS
from agent_harbor.gateway.ask_topic import AskTopic

# ---- A should-fix 1: "own" only when the coordinator finds the handle in his addresses -------------


def test_own_claim_is_accepted_only_for_his_own_addresses(tmp_path, monkeypatch):
    allow = tmp_path / "mail-allowlist.json"
    allow.write_text(json.dumps({"owner_addresses": ["Me@Example.com"]}))
    monkeypatch.setenv("HARBOR_MAIL_ALLOWLIST", str(allow))
    h = Harness(tmp_path / "h")

    def card(to):
        t, why = M.check_proposal(
            h.db.conn, P_, SCOPE, {"to": to, "service": "iMessage", "body": "hola", "match": "own"}
        )
        assert t is not None, why
        return t

    forged = card("+15125550188")  # a session wrote match "own" for a stranger's number
    assert forged["match"] == "typed" and forged.get("warning") is True
    assert card("someone@else.com")["match"] == "typed"
    mine = card("me@example.com")
    assert mine["match"] == "own" and "warning" not in mine


# ---- A should-fix 2: an approval is used only by its own task ----------------------------------------


def test_another_task_cannot_use_an_approval_by_its_id(tmp_path):
    h = now_harness(tmp_path)
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    other = ctx_for(h)  # another session in the same scope, guessing ask-<n>
    no = h.service.engine_desk.call(other, "text_send", {"phase": "check", "approval": aid})
    assert no.status == "refused" and "another task" in no.text
    rep = {"helper_code": 0, "check": {"state": "right"}}
    no = h.service.engine_desk.call(
        other, "text_send", {"phase": "report", "approval": aid, "to": ANDY, "body": BODY, "report": rep}
    )
    assert no.status == "refused"
    ok = h.service.engine_desk.call(ctx, "text_send", {"phase": "check", "approval": aid})
    assert ok.status == "ok", ok.text


# ---- A minor 1: the approved text goes to the helper, not into the ledger -----------------------------


def test_check_returns_the_text_but_the_ledger_keeps_no_copy(tmp_path):
    h = now_harness(tmp_path)
    ctx = ctx_for(h)
    aid = approved_text(h, ctx, body="secreto del texto")
    out = h.service.engine_desk.call(ctx, "text_send", {"phase": "check", "approval": aid})
    assert out.status == "ok" and out.data["input"]["body"] == "secreto del texto"
    row = h.db.one("SELECT result FROM engine_action WHERE action_id=?", (out.action_id,))
    assert "input" not in json.loads(row[0])["data"]
    assert "secreto" not in row[0] and ANDY not in row[0]


# ---- A minor 2: a cancelled card says so in its topic and loses its buttons -------------------------


class _GW:
    def __init__(self, service):
        self.service = service
        self.edits: list[tuple] = []

    async def edit_formatted(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append((chat_id, message_id, text, reply_markup))


async def test_a_cancelled_text_card_gets_one_line_and_its_buttons_go(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, text_ask())
    a = the_ask(h)
    with h.db.tx() as c:
        M.turn_send_off(c, P_, SCOPE, "wrong chat for ask-9")
    notes = h.db.query(
        "SELECT text FROM outbound_message WHERE task_id=? AND kind=?", (a["task_id"], M.CANCEL_KIND)
    )
    assert len(notes) == 1 and "nothing was sent" in notes[0][0]
    h.db.conn.execute(
        "UPDATE outbound_message SET status='sent', telegram_message_id=555 WHERE id=?", (a["outbound_id"],)
    )
    h.db.conn.commit()
    gw = _GW(h.service)
    await AskTopic(gw).strip_cancelled(a["task_id"])
    ((_, mid, text, markup),) = gw.edits
    assert mid == 555 and text.endswith("Stopped.") and markup is None


# ---- A minor 3: one scope off revokes only that scope's approvals --------------------------------------


def test_revoke_with_a_scope_leaves_other_scopes_alone(tmp_path, monkeypatch):
    h = now_harness(tmp_path)
    mine = approved_text(h, ctx_for(h))
    fam = approved_text(h, ctx_for(h), body="otro")
    h.db.conn.execute("UPDATE ask_request SET scope='family:rivera' WHERE ask_id=?", (int(fam[4:]),))
    h.db.conn.commit()
    monkeypatch.setattr(M, "resolve_person", lambda c, s: P_)  # one person in both scopes
    with h.db.tx() as c:
        M.revoke_unused(c, "off", person=P_, scope="family:rivera")
    used = dict(h.db.query("SELECT ask_id, send_used_at FROM ask_request WHERE send_action='messages.send'"))
    assert used[int(fam[4:])] is not None and used[int(mine[4:])] is None


# ---- B minor 1: Tailscale gets PATH, HOME and TAILSCALE_BE_CLI only ---------------------------------


def test_tailscale_env_drops_everything_else():
    e = TS.env(
        {"PATH": "/usr/bin", "HOME": "/Users/x", "HARBOR_WORKER_TOKEN": "t", "HARBOR_ENGINE_TICKET": "k"}
    )
    assert e == {"PATH": "/usr/bin", "HOME": "/Users/x", "TAILSCALE_BE_CLI": "1"}


# ---- B minor 3: preview refuses a person/scope mismatch ----------------------------------------------


def test_preview_refuses_a_person_and_scope_that_do_not_match(tmp_path, monkeypatch, capsys, fake_kind):  # noqa: F811
    from agent_harbor import cli

    h = Harness(tmp_path)
    _person(h)
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    n = h.db.one("SELECT COUNT(*) FROM task")[0]
    argv = ["awareness", "preview", "--person", "owner", "--scope", "personal:robin", "p1test", "1"]
    assert cli.main(argv) == 1
    assert "not owner's" in capsys.readouterr().out
    assert h.db.one("SELECT COUNT(*) FROM task")[0] == n  # nothing queued
    ok = ["awareness", "preview", "--person", "owner", "--scope", "personal:owner", "p1test", "2"]
    assert cli.main(ok) == 0


# ---- B minor 4: a school-year token only when plausible -----------------------------------------------


def test_stray_digits_are_not_a_school_year():
    assert D.week_start("10.26- 10.30 News 2627", "2026-2027") == date(2026, 10, 26)
    # "1213" is not 2012-13: the active year is used instead
    assert D.week_start("10.26- 10.30 Hall 1213 News", "2026-2027") == date(2026, 10, 26)
    assert D.week_start("1.5-1.9 News 2526", "2026-2027") == date(2026, 1, 5)  # last year: kept
    # no active year given: the reference is today's academic year
    assert D.week_start("10.26- 10.30 Hall 1213", None) is None
