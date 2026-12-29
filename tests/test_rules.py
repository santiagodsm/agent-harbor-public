"""W22 (task 0056): corrections become rules, /rules, the weekly review, the rejected-proposal report.

the design notes, 4.5, 1.4, 5.3; NIGHT_PLAN Q5 (one `rule` table, domains engine/files/
alerts, one /rules) and Q6 (alerts: table only, no executor). Covers what can break or touches
safety: a rule can never widen the executor policy; alert rules are refused; the [Always] spool is
loaded once per request id; harbor-files reads agent.sqlite read-only and a caller's rule never
applies to another caller; the engine tool's rule ops go through EngineDesk with [Undo]; ignore
rules filter mail before triage and count hits; /rules buttons only for the owner; the Sunday review
is sent once and lists rejected proposals with their email.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from phase1_helpers import AUTH, STRANGER, Harness, msg_update
from telegram import Update

from agent_harbor.connectors import mail_store as MS
from agent_harbor.coordinator.files_handoff import name_pattern
from agent_harbor.coordinator.rule_requests import RuleRequests, SpoolRuleSink, spool_dir
from agent_harbor.engine import act
from agent_harbor.engine import review as RV
from agent_harbor.engine import rules as R
from agent_harbor.engine.probe_mail import filter_reason
from agent_harbor.files.rules import AgentDbRules, FileFacts, NoRules, name_like
from agent_harbor.gateway import rules_command as RC

ROOT = Path(__file__).resolve().parents[1]
WHO = R.Who()


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def store(h) -> R.RuleStore:
    return R.RuleStore(h.db)


def add_files_rule(h, cond=None, eff=None, **kw) -> int:
    rid, _ = store(h).add(
        WHO,
        "files",
        cond or {"caller": "pilot", "name_like": "statement_oct_*", "ext": "pdf"},
        eff or {"category": "finance", "subject": "chase-bank"},
        creator="owner",
        origin="command",
        **kw,
    )
    return rid


def facts(name="Statement_Oct_2026.pdf", caller="pilot", ext="pdf", topic=None) -> FileFacts:
    return FileFacts(
        file_id=1, scope="personal", caller=caller, mime="application/pdf", ext=ext,
        original_name=name, topic_id=topic,
    )  # fmt: skip


def callback(h, data: str, user: int = AUTH) -> Update:
    uid = h.next_uid()
    return Update.de_json(
        {
            "update_id": uid,
            "callback_query": {
                "id": f"cb{uid}",
                "chat_instance": "ci",
                "data": data,
                "from": {"id": user, "is_bot": False, "first_name": "U"},
                "message": {"message_id": 5, "date": 0, "chat": {"id": user, "type": "private"}, "text": "x"},
            },
        },
        h.bot,
    )


# ---- validation: what a rule may say --------------------------------------------------------------


def test_validation_never_widens_policy_and_alerts_are_not_built():
    # risky action types stay 'ask': a rule cannot make a send silent or merely told
    for v in ("silent", "tell"):
        with pytest.raises(R.RuleError, match="always needs Owner's OK"):
            R.validate("engine", {"action_type": "send_reply"}, {"do": "autonomy", "value": v})
    assert R.validate("engine", {"action_type": "send_reply"}, {"do": "autonomy", "value": "ask"})
    # a silent type may be made more careful
    assert R.validate("engine", {"action_type": "reminder"}, {"do": "autonomy", "value": "tell"})
    # Q6: the alerts domain exists but nothing executes it: refused
    with pytest.raises(R.RuleError, match="Q6"):
        R.validate("alerts", {"service": "x"}, {"do": "notify"})
    for cond, eff in (
        ({"sender": "a@b.com", "path": "/etc"}, {"do": "ignore"}),  # unknown key
        ({}, {"do": "ignore"}),  # no condition
        ({"sender": "not an address"}, {"do": "ignore"}),
        ({"sender_domain": "insurer.com"}, {"do": "delete"}),  # unknown effect
    ):
        with pytest.raises(R.RuleError):
            R.validate("engine", cond, eff)
    with pytest.raises(R.RuleError, match="needs ext"):
        R.validate("files", {"caller": "pilot"}, {"category": "finance"})
    with pytest.raises(R.RuleError):  # a rule names a category, never a path
        R.validate("files", {"ext": "pdf"}, {"category": "../etc"})
    c, e = R.validate("files", {"ext": ".PDF"}, {"category": "finance"})
    assert c == {"caller": "pilot", "ext": "pdf"} and e == {"category": "finance"}


def test_store_is_idempotent_by_request_and_by_content(h):
    a = add_files_rule(h, request_id="20261027T221500Z-0123abcd")
    b = add_files_rule(h, request_id="20261027T221500Z-0123abcd")
    c = add_files_rule(h)  # same rule again without a request id: the existing one
    assert a == b == c and h.db.one("SELECT COUNT(*) FROM rule")[0] == 1
    with pytest.raises(sqlite3.IntegrityError):  # the table itself refuses an unknown domain
        with h.db.tx() as cur:
            cur.execute(
                "INSERT INTO rule (caller, scope, owner, domain, condition, effect, plain, creator, origin,"
                " created_at, updated_at) VALUES ('s','p','o','mail','{}','{}','x','s','x','t','t')"
            )


# ---- W10's [Always] spool -------------------------------------------------------------------------


def test_spool_requests_load_once_and_bad_ones_are_set_aside(h):
    d = spool_dir(h.cfg.home)
    # a request written by the W10 code path (spool sink), as left by an older coordinator
    rid = RuleRequests(h.db, SpoolRuleSink(d)).record(
        "files",
        {"caller": "pilot", "name_like": "telmex_*", "ext": "pdf"},
        {"category": "home", "subject": "telmex"},
        {"file_id": 7},
        f"telegram:{AUTH}",
        "files named like telmex_*.pdf go to home/telmex",
    )
    (d / "files-bad.json").write_text("{not json")
    forged = json.loads((d / f"files-{rid}.json").read_text()) | {"request_id": "20261027T000000Z-ffffffff"}
    forged["requested_by"] = "worker:mini"  # only the owner's buttons make rule requests
    (d / "files-forged.json").write_text(json.dumps(forged))
    assert store(h).drain_spool(d) == (1, 2)
    row = h.db.one("SELECT * FROM rule")
    assert row["request_id"] == rid and row["origin"] == "button" and row["creator"] == "owner"
    assert (d / "done" / f"files-{rid}.json").exists() and len(list((d / "bad").iterdir())) == 2
    # a crash before the move: the same file again makes no second rule
    (d / f"files-{rid}.json").write_bytes((d / "done" / f"files-{rid}.json").read_bytes())
    assert store(h).drain_spool(d) == (1, 0)
    assert h.db.one("SELECT COUNT(*) FROM rule")[0] == 1


def test_for_home_inserts_directly_and_falls_back_to_the_spool(h, monkeypatch):
    rr = RuleRequests.for_home(h.db, h.cfg.home)
    rr.record(
        "files", {"caller": "pilot", "ext": "pdf"}, {"category": "finance"}, {}, f"telegram:{AUTH}", "x"
    )
    assert h.db.one("SELECT COUNT(*) FROM rule")[0] == 1
    assert not spool_dir(h.cfg.home).exists()

    def boom(self, req):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(R.RuleStore, "from_request", boom)
    rr.record("files", {"caller": "pilot", "ext": "jpg"}, {"category": "photos"}, {}, f"telegram:{AUTH}", "y")
    assert len(list(spool_dir(h.cfg.home).glob("files-*.json"))) == 1  # the tap is not lost


# ---- harbor-files: the read-only lookup -----------------------------------------------------------


def test_name_like_matches_the_always_button():
    for n in ("Statement_Oct_2026.pdf", "Facturación 2025-03.PDF", "2026.pdf", "IMG_0001", "a.b.c.txt"):
        assert name_like(n) == name_pattern(n)[0], n


def test_agent_db_rules_read_only_precedence_and_caller_boundary(h, tmp_path):
    general = add_files_rule(h, {"caller": "pilot", "ext": "pdf"}, {"category": "documents"})
    specific = add_files_rule(h)  # name_like + ext: more specific
    add_files_rule(h, {"caller": "family", "ext": "pdf"}, {"category": "family"})
    lk = AgentDbRules(h.db.path, cache_s=0)
    m = lk.match("files", facts())
    assert m is not None and m.rule_id == specific and (m.category, m.subject) == ("finance", "chase-bank")
    assert lk.match("files", facts("Factura.pdf")).rule_id == general
    assert lk.match("files", facts("photo.jpg", ext="jpg")) is None
    assert lk.match("files", facts(caller="other")) is None  # another caller: never
    assert lk.match("engine", facts()) is None
    # removed rules stop applying
    store(h).set_status(specific, "removed", "owner")
    assert lk.match("files", facts()).rule_id == general
    # the connection really is read-only
    conn = sqlite3.connect(f"file:{h.db.path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM rule")
    conn.close()
    # no database / an older schema without `rule`: no rule, never an exception
    assert AgentDbRules(tmp_path / "missing.sqlite").match("files", facts()) is None
    old = tmp_path / "old.sqlite"
    sqlite3.connect(old).execute("CREATE TABLE x (a)").connection.close()
    assert AgentDbRules(old).match("files", facts()) is None
    assert NoRules().match("files", facts()) is None


def test_files_service_uses_the_agent_db_lookup():
    src = (ROOT / "src/agent_harbor/files/__main__.py").read_text()
    assert 'AgentDbRules(cfg.data_dir / "agent.sqlite")' in src and "rules=rules" in src


# ---- engine tool: rule_add / rule_remove / rule_list ----------------------------------------------


async def test_engine_rule_ops_with_undo_and_the_tool_lists_them(h):
    d = h.service.engine_desk
    ctx = d.command_context()
    res = d.call(
        ctx,
        "rule_add",
        {
            "domain": "engine",
            "condition": {"sender_domain": "promo.example.com"},
            "effect": {"do": "ignore"},
            "plain": "ignore mail from promo.example.com",
        },
        request_id="tg:1",
    )
    assert res.status == "ok" and res.text.startswith("New rule") and res.undo, res.text
    rid = res.data["rule_id"]
    a = h.db.one("SELECT * FROM engine_action WHERE type='rule_add'")
    assert a["origin"] == "command" and a["decision"] == "tell"
    assert h.db.one("SELECT result FROM audit_event WHERE operation='engine.rule_add'")["result"] == "ok"
    # risky widening refused with the reason, nothing stored
    bad = d.call(
        ctx,
        "rule_add",
        {"domain": "engine", "condition": {"action_type": "send_reply"},
         "effect": {"do": "autonomy", "value": "silent"}, "plain": "send replies on your own"},
    )  # fmt: skip
    assert bad.status == "refused" and "always needs" in bad.text
    assert d.call(
        ctx, "rule_add", {"domain": "alerts", "condition": {}, "effect": {}, "plain": "x"}
    ).status == ("refused")
    # caller / scope / owner are never arguments
    assert d.call(ctx, "rule_list", {"scope": "family:shared"}).status == "refused"
    listed = d.call(ctx, "rule_list", {})
    assert listed.status == "ok" and listed.data["rules"][0]["rule_id"] == rid
    # [Undo] of the add removes the rule; remove by words; undo of the remove restores it
    note, ok = d.undo(AUTH, AUTH, "private", res.undo)
    assert ok and h.db.one("SELECT status FROM rule WHERE rule_id=?", (rid,))["status"] == "removed"
    store(h).set_status(rid, "active", "owner")
    rm = d.call(ctx, "rule_remove", {"ref": "promo"})
    assert rm.status == "ok" and h.db.one("SELECT status FROM rule")["status"] == "removed"
    assert d.undo(AUTH, AUTH, "private", rm.undo)[1]
    assert h.db.one("SELECT status FROM rule")["status"] == "active"
    # Shelly on her own (chat): allowed, always told with [Undo] (decision 15)
    sh = act.CallContext("shelly", act.DEFAULT_SCOPE, act.OWNER, "shelly", "chat")
    r2 = d.call(
        sh,
        "rule_add",
        {"domain": "files", "condition": {"ext": "heic"}, "effect": {"category": "photos"}, "plain": "x"},
    )
    assert (
        r2.status == "ok"
        and h.db.one("SELECT creator FROM rule WHERE rule_id=?", (r2.data["rule_id"],))["creator"] == "shelly"
    )
    # the MCP server now offers the three rule tools
    spec = importlib.util.spec_from_file_location("engine_server_w22", ROOT / "tools/engine/server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    names = {t["name"] for t in mod.tools()}
    assert {"rule_add", "rule_remove", "rule_list"} <= names


# ---- mail: ignore rules before triage, preferences in the prompt, hit counts ----------------------


def test_mail_ignore_rules_filter_before_triage_and_count_hits(h):
    rid, _ = store(h).add(
        WHO, "engine", {"sender_domain": "promo.example.com", "subject_has": ["sale"]}, {"do": "ignore"},
        creator="owner", origin="words",
    )  # fmt: skip
    store(h).add(
        WHO, "engine", {"matter_kind": "school"}, {"do": "calendar", "value": "Family"},
        plain="school things go on the Family calendar", creator="owner", origin="words",
    )  # fmt: skip
    lease = store(h).mail_lease(WHO.scope)
    assert lease["ignore_rules"] == [
        {"id": rid, "sender_domain": "promo.example.com", "subject_has": ["sale"]}
    ] and lease["preferences"] == ["school things go on the Family calendar"]

    def msg(sender, subject, mailbox="INBOX"):
        return MS.MailMessage(
            rowid=1, message_id="<m@x>", account="acc", mailbox=mailbox, sender_address=sender,
            sender_name="", subject=subject, date_sent=None, date_received=None, emlx_path=None,
        )  # fmt: skip

    cfg = {"ignore_rules": lease["ignore_rules"]}
    assert filter_reason(msg("offers@mail.promo.example.com", "Big SALE today"), cfg) == f"rule {rid}"
    assert filter_reason(msg("offers@promo.example.com", "Your invoice"), cfg) is None  # both keys must hold
    assert filter_reason(msg("offers@promo.example.com", "sale", mailbox="Shelly"), cfg) is None  # hand-off
    store(h).mail_hits(WHO.scope, f"rule {rid}")
    store(h).mail_hits(WHO.scope, "ignored sender")
    assert h.db.one("SELECT hits FROM rule WHERE rule_id=?", (rid,))["hits"] == 1


# ---- /rules ---------------------------------------------------------------------------------------


async def test_rules_command_lists_and_removes_only_for_owner(h):
    await h.start()
    rid = add_files_rule(h, plain="files named like statement_oct_*.pdf go to finance/chase-bank")
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/rules"))
    out = h.db.query("SELECT * FROM outbound_message WHERE text LIKE '%Rules (1)%'")
    assert len(out) == 1 and "statement_oct_*" in out[0]["text"] and "0 hits" in out[0]["text"]
    assert f"rl:r:{rid}" in out[0]["reply_markup"]
    # a stranger's button does nothing
    await h.gw.rules.on_callback(callback(h, f"rl:r:{rid}", user=STRANGER))
    assert h.db.one("SELECT status FROM rule")["status"] == "active"
    await h.gw.handle_update(callback(h, f"rl:r:{rid}"))
    assert h.db.one("SELECT status FROM rule")["status"] == "removed"
    a = h.db.one("SELECT * FROM engine_action WHERE type='rule_remove'")
    assert a["origin"] == "command"
    conf = h.db.query("SELECT * FROM outbound_message WHERE text LIKE '%Removed rule%'")
    assert len(conf) == 1 and "eng:u:" in conf[0]["reply_markup"]  # W14's [Undo]
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/rules rejected"))
    assert h.db.one("SELECT 1 FROM outbound_message WHERE text LIKE '%No rejected proposals%'")


# ---- weekly review and rejected proposals ---------------------------------------------------------


def rejected_email(h):
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO seen_item (caller, scope, owner, source, external_id, first_seen_at)"
            " VALUES ('shelly', ?, 'owner', 'mail:acc', '<evil@x>', ?)",
            (WHO.scope, h.db.now()),
        )
        iid = c.execute("SELECT item_id FROM seen_item").fetchone()[0]
        c.execute(
            "INSERT INTO mail_item (item_id, caller, scope, owner, account, mailbox, message_id,"
            " sender_address, sender_name, subject, state, created_at) VALUES"
            " (?, 'shelly', ?, 'owner', 'acc', 'INBOX', '<evil@x>', 'bad@evil.example', '',"
            " 'Urgent wire', 'triaged', ?)",
            (iid, WHO.scope, h.db.now()),
        )
    h.db.audit(
        "engine",
        "engine.rejected",
        "rejected",
        entity="engine_action:999",
        metadata={"type": "wire_money", "reason": "action type not allowed", "message_id": "<evil@x>"},
    )


async def test_weekly_review_once_on_sunday_with_rules_and_rejected(h, monkeypatch):
    monkeypatch.setattr(RC.RulesDesk, "tz", property(lambda self: "UTC"))
    await h.start()
    add_files_rule(h, plain="pdf statements go to finance")
    rejected_email(h)
    # Sunday 2026-10-25 12:00 UTC: before 18:00, nothing
    assert RV.review_due(h.db, WHO.scope, h.clock(), "UTC") is None
    assert await h.gw.rules.weekly() is False
    h.clock.t = datetime(2026, 10, 25, 18, 5, tzinfo=UTC)
    assert await h.gw.rules.weekly() is True
    rows = h.db.query("SELECT * FROM outbound_message WHERE kind='rules:review'")
    assert len(rows) == 1
    text = rows[0]["text"]
    assert "Weekly review" in text and "pdf statements go to finance" in text
    assert (
        "wire_money: action type not allowed" in text and "Urgent wire" in text and "bad@evil.example" in text
    )
    matters = h.db.topic_by_key(AUTH, "matters")
    assert rows[0]["message_thread_id"] == matters["message_thread_id"]
    # once per week, also after a restart
    h.clock.t = datetime(2026, 10, 25, 19, 0, tzinfo=UTC)
    assert await h.gw.rules.weekly() is False
    assert h.db.one("SELECT COUNT(*) FROM engine_review")[0] == 1
    # Monday: not due; the report on demand still works
    h.clock.t = datetime(2026, 10, 26, 18, 5, tzinfo=UTC)
    assert RV.review_due(h.db, WHO.scope, h.clock(), "UTC") is None
    assert "Urgent wire" in RV.rejected_report(h.db, WHO.scope, h.clock())


def test_empty_week_sends_nothing(h):
    text, n = RV.build_review(h.db, WHO.scope, h.clock(), "UTC")
    assert n == 0
