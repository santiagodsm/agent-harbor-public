"""Task 0081 (A4a): settings core (the design notes-7.3, 8A.2, 10 "A4a").

Rename by tap (replies signed with the new name, no restart), old and new name both route, /mini
unchanged, 24 h expiry, undo without a tap, quiet hours move the policy window the same minute,
Haiku refused with a reason, models.<role> reaches model_for, and the tap's guards.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness
from test_ask_tool import callback
from test_bot_commands import complete

from agent_harbor import agents, profile_seed
from agent_harbor import profile as PF
from agent_harbor.awareness import models as MD
from agent_harbor.awareness import settings as S
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.engine import act
from agent_harbor.engine import matters as M
from agent_harbor.engine import review as RV

P, SC = "owner", "personal:owner"


@pytest.fixture(autouse=True)
def _unbind():
    yield
    S.unbind()  # never leak a rename into another test


def seeded(tmp_path) -> Harness:
    h = Harness(tmp_path)
    PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES)
    S.invalidate()
    return h


def prop(h, key: str, value) -> dict:
    """A proposal by his command (what /settings set does)."""
    return S.propose(h.db, P, SC, key, value, requested_by=f"telegram:{AUTH}", origin="command")


def approve(h, row) -> S.Decision:
    return S.decide(h.db, row["change_id"], True, AUTH, AUTH, "private", row["payload_sha256"][:12])


def cards(h) -> list:
    return [r for r in h.db.query("SELECT * FROM outbound_message WHERE kind='settings:card' ORDER BY id")]


def button(markup_json: str, label: str) -> str:
    for row in json.loads(markup_json)["inline_keyboard"]:
        for b in row:
            if b["text"].startswith(label):
                return b["callback_data"]
    raise AssertionError(f"no {label} button")


def last_markup(h) -> str:
    return h.db.query(
        "SELECT reply_markup FROM outbound_message WHERE reply_markup IS NOT NULL ORDER BY id DESC LIMIT 1"
    )[0][0]


def words_ctx(h, origin: str = "words") -> act.CallContext:
    conv = h.db.conversation_for(AUTH, None, "general", "General", None)
    actor = P if origin == "words" else "shelly"
    return act.CallContext("shelly", SC, P, actor, origin, None, conv["conversation_id"])


async def tap(h, data: str, user: int = AUTH) -> str:
    await h.gw.handle_update(callback(h, data, user))
    return h.bot.calls[-1][1].get("text", "") if h.bot.calls else ""


def answers(h) -> list[str]:
    return [d.get("text", "") for e, d in h.bot.calls if e == "answerCallbackQuery"]


# ---- rename by tap -------------------------------------------------------------------------------


async def test_call_yourself_luna_by_tap_signs_replies_without_restart(tmp_path):
    h = seeded(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    # "call yourself Luna" -> act session -> setting_propose (his words)
    res = h.service.engine_desk.call(
        words_ctx(h), "setting_propose", {"key": "agent.mini-worker.name", "value": "Luna"}
    )
    assert res.status == "ok", res.text
    (card,) = cards(h)
    assert "from Shelly to Luna" in card["text"] and card["text"].startswith("🐬 Pilot:")
    assert agents.display("mini-worker") == "🐢 Shelly"  # nothing changes before the tap
    await tap(h, button(card["reply_markup"], "Approve"))
    assert "Done: Shelly is Luna now." in answers(h)[-1]
    row = h.db.one("SELECT * FROM setting WHERE key='agent.mini-worker.name'")
    assert json.loads(row["value"]) == "Luna" and row["version"] == 1
    st = h.db.one("SELECT status FROM setting_change WHERE change_id=?", (row["change_id"],))
    assert st[0] == "applied"
    assert h.db.one("SELECT 1 FROM audit_event WHERE operation='setting.change' AND result='ok'")
    # same process, no restart: the next reply is signed with the new name, the lease knows it
    assert agents.display("mini-worker") == "🐢 Luna"
    await h.send("how is docker?", thread_id=topics["mac_mini"])
    lease = mini.post("/v1/lease/next").json()["task"]
    assert lease["agent"]["name"] == "Luna" and "You are Luna" in lease["agent"]["intro"]
    complete(mini, lease, result="docker is fine")
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"] == "🐢 Luna: docker is fine"
    # identity never changes with a name: the engine caller stays 'shelly'
    assert h.service.engine_desk.caller_name("mini-worker") == "shelly"


async def test_old_and_new_name_both_route_and_mini_command_is_unchanged(tmp_path):
    h = seeded(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    row = prop(h, "agent.mini-worker.name", "Luna")
    assert approve(h, row).ok
    assert agents.parse_explicit_target("luna: check docker") == ("mini-worker", "check docker")
    assert agents.parse_explicit_target("shelly: check docker") == ("mini-worker", "check docker")
    assert agents.parse_explicit_target("@Luna hi") == ("mini-worker", "hi")
    assert agents.by_command("mini") == "mini-worker" and agents.by_command("luna") is None
    aa = topics["all_agents"]
    await h.send("luna: is my macbook backed up?", thread_id=aa)  # explicit beats the MacBook hint
    await h.send("shelly: is my macbook backed up?", thread_id=aa)
    await h.send("/mini how is docker?", thread_id=topics["macbook"])
    assert [h.db.task(i)["target_agent"] for i in (1, 2, 3)] == ["mini-worker"] * 3
    assert h.db.task(3)["prompt"] == "how is docker?"
    assert "mini" in h.gw.agent_commands and "luna" not in h.gw.agent_commands


# ---- expiry, undo, guards --------------------------------------------------------------------------


async def test_pending_change_expires_after_24_hours(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.send("/settings set quiet_hours 23:00-07:00")
    (card,) = cards(h)
    h.clock.advance(24 * 3600 + 1)
    await tap(h, button(card["reply_markup"], "Approve"))
    assert "expired" in answers(h)[-1]
    assert h.db.one("SELECT status FROM setting_change")[0] == "expired"
    assert h.db.one("SELECT COUNT(*) FROM setting")[0] == 0
    # the hourly hook expires the rest without a tap
    prop(h, "tone", "warm and short")
    assert S.expire(h.db, h.clock() + timedelta(hours=23)) == 0
    assert S.expire_hourly(h.service, h.clock() + timedelta(hours=25)) == 1


async def test_undo_restores_without_a_second_tap_and_keeps_the_alias(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.send("/settings set agent.mini-worker.name Luna")
    (card,) = cards(h)
    await tap(h, button(card["reply_markup"], "Approve"))
    assert agents.display("mini-worker") == "🐢 Luna"
    n_cards = len(cards(h))
    await tap(h, button(last_markup(h), "Undo"))  # the [Undo] under "Done: ..."
    assert answers(h)[-1].startswith("Undone: ")
    assert agents.display("mini-worker") == "🐢 Shelly"
    assert h.db.one("SELECT COUNT(*) FROM setting")[0] == 0  # back to the agents.json default
    assert len(cards(h)) == n_cards  # no new card: the undo needed no approval
    st = [r["status"] for r in h.db.query("SELECT status FROM setting_change ORDER BY change_id")]
    assert st == ["undone", "applied"]
    assert agents.parse_explicit_target("luna: hi") == ("mini-worker", "hi")  # an old name stays
    # history shows both, the current value has no undo left
    await h.send("/settings history")
    text = h.bot.sent()[-1]["text"]
    assert "agent.mini-worker.name" in text and "undo of #1" in text


async def test_tap_guards_stranger_group_hash_and_twice(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    row = prop(h, "language", "es")
    cid, h12 = row["change_id"], row["payload_sha256"][:12]
    assert S.decide(h.db, cid, True, STRANGER, STRANGER, "private", h12).text == "Not allowed."
    assert S.decide(h.db, cid, True, AUTH, -100, "supergroup", h12).text == "Not allowed."
    assert "does not match" in S.decide(h.db, cid, True, AUTH, AUTH, "private", "0" * 12).text
    assert S.decide(h.db, cid, True, AUTH, AUTH, "private", h12).ok
    assert S.decide(h.db, cid, True, AUTH, AUTH, "private", h12).text == "Already applied."
    assert S.effective(h.db, P, SC, "language") == "es"
    refused = h.db.query(
        "SELECT COUNT(*) FROM audit_event WHERE operation='setting.change' AND result='refused'"
    )
    assert refused[0][0] == 3
    # a card made before another change is stale: nothing applied
    a = prop(h, "tone", "warm")
    b = prop(h, "tone", "dry")
    assert approve(h, b).ok
    d = approve(h, a)
    assert not d.ok and "changed since" in d.text and S.effective(h.db, P, SC, "tone") == "dry"


async def test_only_his_own_messages_propose_and_a4b_keys_wait(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    desk = h.service.engine_desk
    for origin in ("job:4", "handoff"):  # T3-driven sessions never propose a setting
        res = desk.call(words_ctx(h, origin), "setting_propose", {"key": "tone", "value": "loud"})
        assert res.status == "refused" and "own messages" in res.text
    # task 0085 (A4b): access.* is writable now; the key without enforcement still waits
    res = desk.call(words_ctx(h), "setting_propose", {"key": "access.mail.accounts", "value": ["x@y.z"]})
    assert res.status == "refused" and "cannot be changed from Telegram yet" in res.text
    res = desk.call(words_ctx(h), "setting_propose", {"key": "agent.mini-worker.name", "value": "Inky"})
    assert res.status == "refused" and "already names someone else" in res.text
    assert h.db.one("SELECT COUNT(*) FROM setting_change")[0] == 0
    res = desk.call(words_ctx(h), "setting_show", {"key": "quiet_hours"})
    assert res.status == "ok" and res.text == "quiet_hours: 22:00-07:00 (default)"


# ---- quiet hours, schedulers, models ---------------------------------------------------------------


async def test_quiet_hours_change_moves_the_policy_window_the_same_minute(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    now = datetime(2026, 10, 28, 22, 30, tzinfo=UTC)
    assert S.in_quiet_hours(h.db, P, SC, now, "UTC") and M.quiet_hours(now, "UTC")
    row = prop(h, "quiet_hours", "23:00-07:00")
    assert approve(h, row).ok
    assert not S.in_quiet_hours(h.db, P, SC, now, "UTC")  # the policy (A7) reads it at once
    assert not M.quiet_hours(now, "UTC")  # engine/matters.py via the coordinator cache
    assert M.quiet_hours(now.replace(hour=23, minute=0), "UTC")
    assert not M.quiet_hours(now.replace(hour=7, minute=0), "UTC")
    assert S.quiet_window(h.db, P, SC) == ("23:00", "07:00")
    # another person's setting never moves his window
    assert not S.in_quiet_hours(h.db, "andy", "personal:andy", now.replace(hour=12), "UTC")


async def test_weekly_review_time_is_read_by_the_scheduler(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    sat9 = datetime(2026, 10, 31, 9, 0, tzinfo=UTC)  # a Saturday
    assert RV.review_due(h.db, SC, sat9, "UTC") is None
    assert RV.review_due(h.db, SC, datetime(2026, 11, 1, 18, 5, tzinfo=UTC), "UTC") is not None  # Sun 18:00
    row = prop(h, "weekly_review.time", "Sat 09:00")
    assert approve(h, row).ok
    assert RV.review_due(h.db, SC, sat9, "UTC") is not None
    assert S.morning_brief(h.db, P, SC) == ("07:30", "model")
    assert S.week_brief_time(h.db, P, SC) == (6, "17:00")


def test_use_haiku_for_triage_is_refused_with_a_reason():
    with pytest.raises(ValueError) as e:
        S.check("models.triage_mail", "Haiku")
    assert str(e.value) == REG.HAIKU_REASON and "\n" not in str(e.value)
    with pytest.raises(ValueError, match="must be one of sonnet, opus"):
        S.check("models.triage_mail", "local")
    assert S.check("models.triage_mail", "Opus") == "opus"


async def test_haiku_by_words_is_refused_and_models_setting_reaches_model_for(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    res = h.service.engine_desk.call(
        words_ctx(h), "setting_propose", {"key": "models.triage_mail", "value": "haiku"}
    )
    assert res.status == "refused" and "Haiku is not allowed" in res.text
    assert MD.lease_model(h.db.conn, "triage_mail", P, SC, env={}) == "sonnet"
    await h.send("/settings set models.triage_mail opus")
    (card,) = cards(h)
    await tap(h, button(card["reply_markup"], "Approve"))
    assert MD.lease_model(h.db.conn, "triage_mail", P, SC, env={}) == "opus"
    assert MD.lease_model(h.db.conn, "triage_web", P, SC, env={}) == "sonnet"  # one role only


async def test_settings_command_shows_sources_and_only_in_his_private_chat(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.send("/settings")
    text = h.bot.sent()[-1]["text"]
    assert "agent.mini-worker.name: Shelly (default)" in text
    assert "quiet_hours: 22:00-07:00 (default)" in text and "access.mail" not in text
    assert "access.drive.work: full (default)" in text  # task 0085 (A4b)
    row = prop(h, "push.max_per_hour", 3)
    approve(h, row)
    await h.send("/settings")
    assert "push.max_per_hour: 3 (changed 2026-10-25 by you)" in h.bot.sent()[-1]["text"]
    await h.send("/settings set language fr")
    assert "Not proposed: language must be one of auto, es, en." in h.bot.sent()[-1]["text"]


async def test_coordinator_rename_signs_pilot_lines(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    row = prop(h, "coordinator.emoji", "🦭")
    assert approve(h, row).ok
    assert agents.pilot_says("hi") == "🦭 Pilot: hi"
    S.unbind()
    assert agents.pilot_says("hi") == "🐬 Pilot: hi"  # no cache bound: the agents.json identity
