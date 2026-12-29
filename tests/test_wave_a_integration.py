"""Wave A integration seams (task 0050): W13 matters behind W14's engine and W15's email path,
W13's change commands and Matters-topic words through W14 (the design notes, 24.4, 25)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, Harness
from test_engine_tool import callback, reply_update
from test_matters import World, datas, labels

from agent_harbor.engine import act
from agent_harbor.engine import matters as M
from agent_harbor.engine.email_matters import MatterSpec
from agent_harbor.engine.matters_adapter import MattersAdapter

TZ = "America/Denver"


@pytest.fixture
def h(tmp_path):
    h = Harness(tmp_path)
    h.clock.t = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)
    h.service.cfg = dataclasses.replace(h.cfg, matters_tz=TZ)
    return h


def actions(h, **where):
    sql = "SELECT * FROM engine_action"
    if where:
        sql += " WHERE " + " AND ".join(f"{k}=?" for k in where)
    return h.db.query(sql + " ORDER BY action_id", tuple(where.values()))


# ---- one adapter, wired in the coordinator --------------------------------------------------------


def test_coordinator_wires_one_real_adapter_for_engine_and_email(h):
    s = h.service
    assert isinstance(s.matters_port, MattersAdapter)
    assert s.engine_desk.matters is s.matters_port and s.email.matters is s.matters_port
    assert s.matters_port.available() and s.matters_port.tz() == TZ


def test_engine_ops_write_w13_matters_and_undo_restores(h):
    d = h.service.engine_desk
    r = d.call(d.command_context(), "matter_create", {"title": "Gym membership", "kind": "bill"})
    assert r.status == "ok"
    mid = r.data["matter_id"]
    row = M.Matters(h.db).get(mid)
    assert row["scope"] == act.DEFAULT_SCOPE and row["state"] == "open" and row["creator"] == "owner"
    assert row["next_action_at"]  # PA 1.2: defaulted to tomorrow 09:00 local
    close = d.command(None, "matter", f"{mid} drop")
    assert close.status == "ok" and M.Matters(h.db).get(mid)["state"] == "dropped"
    # W13 history records who and why (origin command), W14 keeps its own action row
    ev = M.Matters(h.db).events(mid)
    assert ev[-1]["actor"] == "owner" and ev[-1]["origin"] == "command"
    assert [a["type"] for a in actions(h)] == ["matter_create", "matter_close"]
    assert d.undo(AUTH, AUTH, "private", close.undo)[1] is True
    assert M.Matters(h.db).get(mid)["state"] == "open"
    # list/get through the port: plain dicts, query filter
    port = h.service.matters_port
    assert [m["matter_id"] for m in port.list(scope=act.DEFAULT_SCOPE, query="gym")] == [mid]
    assert port.list(scope=act.DEFAULT_SCOPE, query="dentist") == []


def test_undo_of_a_close_after_the_date_passed_reopens_with_a_new_date(h):
    port = h.service.matters_port
    mid = port.open(
        caller="shelly", scope=act.DEFAULT_SCOPE, owner="owner", actor="shelly", origin="chat",
        title="Old thing", next_action_at="2026-10-29T03:00:00Z",
    )
    prev = port.update(mid, actor="shelly", origin="chat", state="done")
    assert prev == {"state": "open"}  # only W13's public fields; closed_at stays W13's
    h.clock.t += timedelta(days=2)
    port.update(mid, actor="owner", origin="undo", **prev)
    row = M.Matters(h.db).get(mid)
    assert row["state"] == "open" and row["next_action_at"] > "2026-10-31"


async def test_handle_this_opens_a_real_matter_with_its_telegram_link(h):
    topics = await h.start()
    await h.gw.handle_update(reply_update(h, "handle this", topics["mac_mini"], 4242, "Pay the school fee"))
    rows = M.Matters(h.db).list(act.DEFAULT_SCOPE)
    assert len(rows) == 1 and rows[0]["title"] == "Pay the school fee"
    links = M.Matters(h.db).links(rows[0]["matter_id"])
    assert [(lk["kind"], lk["ref"]) for lk in links] == [("note", f"telegram:{AUTH}:4242")]
    t = h.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    assert t["capability_class"] == act.HANDOFF_CLASS


def test_email_path_opens_one_matter_per_email_in_local_time(h):
    port = h.service.email.matters
    spec = MatterSpec(
        caller="shelly", scope=act.DEFAULT_SCOPE, owner="owner", origin="item:mail:<a1@x>",
        message_id="<a1@x>", title="Claim 4471: send bill", kind="insurance", next_action="send it",
        next_action_at="2026-11-03T09:00:00", due_at="2026-11-15T23:59:00", priority="high",
        summary="From Insurer: claim",
    )
    mid = port.open_for_item(spec)
    assert port.open_for_item(spec) == mid  # keyed by the email
    assert port.find_by_email(act.DEFAULT_SCOPE, "<a1@x>") == mid
    row = M.Matters(h.db).get(mid)
    assert M.local(row["next_action_at"], TZ).hour == 9  # naive = local time, not UTC
    assert row["card_state"] == "post"  # the Matters desk posts its card
    port.link(mid, "reminder", "x-apple-reminder://1", "Send bill", "engine_action:7")
    port.note(mid, "Draft reply saved in Mail", "engine_action:8")
    links = {(lk["kind"], lk["ref"]) for lk in M.Matters(h.db).links(mid)}
    assert ("reminder", "x-apple-reminder://1") in links
    assert M.Matters(h.db).events(mid)[-1]["text"] == "Draft reply saved in Mail"


# ---- W13's commands and words go through W14 --------------------------------------------------------


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


async def test_matter_and_job_commands_are_engine_operations_with_w14_undo(w):
    mid = w.open()
    await w.desk.deliver()
    out = await w.cmd(f"/matter {mid} done")
    assert w.m.get(mid)["state"] == "done" and labels(out["reply_markup"]) == ["Undo"]
    undo = datas(out["reply_markup"])[0]
    assert undo.startswith("eng:u:")
    a = w.db.one("SELECT * FROM engine_action WHERE type='matter_close'")
    assert a["origin"] == "command"
    await w.h.gw.handle_update(callback(w.h, undo))
    assert w.m.get(mid)["state"] == "open"
    out = await w.cmd(f"/matter {mid} snooze tomorrow 10:00")
    assert M.local(w.m.get(mid)["next_action_at"], "America/Denver").hour == 10
    assert w.db.one("SELECT origin FROM engine_action WHERE type='matter_update'")["origin"] == "command"
    from test_matters import make_job

    jid = make_job(w)
    out = await w.cmd(f"/job {jid} pause")
    assert w.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "paused"
    assert datas(out["reply_markup"])[0].startswith("eng:u:")
    out = await w.cmd(f"/job {jid} every day 08:00")
    assert w.db.one("SELECT schedule FROM job WHERE job_id=?", (jid,))["schedule"] == "cron 0 8 * * *"
    assert {r["type"] for r in w.db.query("SELECT type FROM engine_action")} >= {"job_pause", "job_update"}


async def test_watch_and_plain_matters_words_are_ordinary_full_chat_tasks(w):
    # task 0142: no Telegram surface makes a restricted act task any more; /watch and a plain
    # message in Matters are ordinary Shelly chat turns (full tool catalog), with context
    mid = w.open()
    await w.desk.deliver()
    await w.h.gw.handle_update(w.message("/watch my insurance inbox", None))
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    assert t["capability_class"] is None and "my insurance inbox" in t["prompt"]
    assert t["target_agent"] == "mini-worker" and t["kind"] == "chat"
    await w.h.gw.handle_update(w.message("move the school thing to friday", w.thread()))
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    assert t["capability_class"] is None and "move the school thing" in t["prompt"]
    assert "Open matters" in t["prompt"] and "UNTRUSTED DATA" in t["prompt"]
    assert w.db.one("SELECT COUNT(*) n FROM task WHERE capability_class=?", (act.ACT_CLASS,))["n"] == 0
    # a reply to a card keeps the full Shelly session with the matter's fenced context (W13)
    await w.h.gw.handle_update(w.message("did they answer?", w.thread(), reply_to=w.card_msg_id(mid)))
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    assert t["capability_class"] is None and "UNTRUSTED DATA" in t["prompt"]


def test_matter_command_payload_is_json_safe(w):
    # the snooze argument carries an ISO time with an offset; W14 stores the resolved payload
    mid = w.open()
    r = w.h.service.engine_desk.command(None, "matter", f"{mid} snooze 2026-11-02T10:00:00-07:00", 1)
    assert r.status == "ok"
    payload = json.loads(w.db.one("SELECT payload FROM engine_action WHERE type='matter_update'")["payload"])
    assert payload["id"] == mid and payload["next_action_at"].endswith("Z")


# ---- lease key collision: W14's ticket and W15's email-step data both live in lease["engine"] -------


def test_chat_lease_with_engine_ticket_runs_as_a_chat_not_an_email_step(tmp_path):
    from phase1_helpers import MINI_TOKEN

    from agent_harbor.worker import runner_claude
    from agent_harbor.worker.daemon import WorkerDaemon

    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "hi", "mini-worker")
    seen = []

    def run_task(cfg, task, label, tick):
        seen.append(task)
        return runner_claude.RunResult(True, "ok", None, None, None, None, None, None)

    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN), run_task=run_task)
    d.register()
    d.run_once()
    assert len(seen) == 1 and "ticket" in seen[0]["engine"]  # W14's ticket, routed to the chat runner


def test_email_step_lease_keeps_its_engine_data_and_gets_no_ticket(tmp_path):
    from agent_harbor.coordinator import engine_api

    h = Harness(tmp_path)
    tokens = {"a1" * 32: "mini-worker"}
    email_lease = {"kind": "chat", "task_id": 1, "execution_id": 1, "fencing_token": 1,
                   "required_capability": "engine_email", "engine": {"mode": "watch", "job_id": 3}}
    assert engine_api.lease_fields(h.service, "mini-worker", dict(email_lease), tokens) == email_lease
