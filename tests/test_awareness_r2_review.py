"""Task 0094, round-2 review fixes (findings 1, 2, 4, 5, 6, 8; the design notes "0094 round-2 review").

1. A tracker source's lease hook that raises costs only that source; any error building a tracker
   lease closes only that step (savepoint): lease_next goes on leasing the next task.
2. Mail and Drive sources only for the accounts' owner in `personal:<person>`, from one account
   map (access.DRIVE_ACCOUNTS); checked at create/update, at every lease and in the readers.
4. The audit hook marks (never blocks) Bash commands naming the access env flags or catalog dir.
5. The [Undo] of a calendar event / reminder is refused when that write setting is off.
6. Access messages name the person (snapshot) or "the owner", never a hardcoded name.
8. Mail / Drive sources only from his own words, chat or command; never a job or a hand-off.
"""

from __future__ import annotations

import dataclasses
import io
import json

import pytest
from test_access_a4b import snap
from test_awareness_tracker_sources import OWN, cloud, create, mail, rig_with  # noqa: F401
from test_awareness_trackers import SCOPE, Rig
from test_email_path import Helper, _allow

from agent_harbor.awareness import access as A
from agent_harbor.awareness import tracker_sources as AS
from agent_harbor.awareness import trackers as TR
from agent_harbor.engine import tool_cli
from agent_harbor.worker import audit_hook
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import tracker_sources as WS
from agent_harbor.worker.engine_tracker import SourceSkipped

MAIL = {"mail": {"senders": ["ana@builder.example"]}}
DRIVE = {"drive": {"paths": ["My Drive/Casa/Remodel"]}}


def with_origin(rig, origin: str):
    return dataclasses.replace(rig.words, origin=origin, actor="shelly")


# ---- 1. a raising lease hook / lease builder never stalls leasing -----------------------------------


def test_raising_source_hook_skips_only_that_source(tmp_path, monkeypatch):
    rig = rig_with(tmp_path, monkeypatch)
    from test_awareness_tracker_sources import _web_job

    jid = _web_job(rig.h.db, "School")
    create(rig, {"web": {"job_ids": [jid]}, "calendar": {}}, title="School year", kind="school")

    def boom(c, t, scfg, now):
        raise RuntimeError("bug in a hook")

    monkeypatch.setitem(TR.SOURCES, "web", dataclasses.replace(TR.SOURCES["web"], lease=boom))
    [(eng, res)] = rig.run()
    assert eng["mode"] == "tracker" and eng["source_data"]["web"] == {
        "error": "lease data failed (RuntimeError)"
    }
    rep = json.loads(res.result)["engine"]
    assert res.ok and rep["skipped_sources"] == ["web: lease data failed (RuntimeError)"]
    with pytest.raises(SourceSkipped, match="lease data failed"):  # the reader refuses it too
        WS.read_web({"source_data": {"web": {"error": "lease data failed"}}}, {"job_ids": [jid]}, rig.s, None)


def test_a_failing_tracker_lease_closes_only_that_step_and_the_next_task_is_leased(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    bad = rig.create(title="Vacations")
    good = rig.create(title="Trips")
    real = TR._known

    def known(c, tid):
        if tid == bad:
            c.execute("UPDATE tracker SET brief='half-written' WHERE tracker_id=?", (tid,))  # rolled back
            raise RuntimeError("bug while building the lease")
        return real(c, tid)

    monkeypatch.setattr(TR, "_known", known)
    out = rig.run()
    modes = sorted((e.get("mode"), e.get("decision")) for e, _ in out)
    assert modes == [("closed", "tracker lease failed"), ("tracker", None)]
    leased = [e["tracker_id"] for e, _ in out if e.get("mode") == "tracker"]
    assert leased == [good]
    assert rig.tracker(bad)["brief"] != "half-written"  # only this step's writes were undone
    assert rig.h.db.one("SELECT COUNT(*) FROM task WHERE status='queued'")[0] == 0


# ---- 2. mail and Drive: the accounts' owner in his own scope only -----------------------------------


def test_one_account_map_and_ownership_rules():
    assert tool_cli.DRIVE_ACCOUNTS is A.DRIVE_ACCOUNTS
    assert A.personal_accounts("owner", SCOPE) == {"personal": A.DRIVE_ACCOUNTS["personal"]}  # never work
    assert A.personal_accounts("andy", "personal:andy") == {}
    assert A.personal_accounts("owner", "family:rivera") == {}
    assert AS.DRIVE_ACCOUNT_KEYS == ("personal",)
    for person, scope in (("andy", "personal:andy"), ("owner", "family:rivera"), ("owner", "personal")):
        for src in (MAIL, DRIVE):
            with pytest.raises(ValueError, match="accounts' owner"):
                TR.check_source_rights(TR.clean_sources(src)[0], person, scope, "words")
    TR.check_source_rights(
        TR.clean_sources({"calendar": {}})[0], "andy", "personal:andy", "job:3"
    )  # calendar: ok
    # the coordinator's lease hooks say the same at every refresh
    other = {"person": "andy", "scope": "personal:andy", "tracker_id": 1}
    assert "error" in AS.mail_lease(None, other, {}, None)
    assert "error" in AS.drive_lease(None, other, {"account": "personal"}, None)
    me = {"person": "owner", "scope": SCOPE, "tracker_id": 1}
    assert AS.mail_lease(None, me, {}, None) == {"ok": True, "person": "owner"}
    assert "error" in AS.drive_lease(None, me, {"account": "work"}, None)


def test_readers_refuse_another_person_scope_or_a_lease_without_permission(
    tmp_path,
    monkeypatch,
    mail,  # noqa: F811
    cloud,  # noqa: F811
):
    rig = rig_with(tmp_path, monkeypatch, mail=mail, cloud=cloud)
    cfg_d, cfg_m = {"paths": ["My Drive/Casa/Remodel"]}, {"senders": ["@b.example"]}
    andy = {**OWN, "person": "andy", "scope": "personal:andy"}
    family = {**OWN, "scope": "family:rivera"}
    no_perm = {**OWN, "source_data": {}}
    refused = {
        **OWN,
        "source_data": {"mail": {"error": "not the owner"}, "drive": {"error": "not the owner"}},
    }
    for eng in (andy, family, no_perm, refused):
        with pytest.raises(SourceSkipped):
            WS.read_mail(eng, cfg_m, rig.s, lambda: True)
        with pytest.raises(SourceSkipped):
            WS.read_drive(eng, cfg_d, rig.s, lambda: True)
    with pytest.raises(SourceSkipped, match="not read by trackers"):  # the work account, even for him
        WS.read_drive(OWN, {**cfg_d, "account": "work"}, rig.s, lambda: True)
    assert WS.read_drive(OWN, cfg_d, rig.s, lambda: True).candidates  # his own: read as before


def test_a_stored_mail_source_of_another_scope_is_skipped_at_lease(tmp_path, monkeypatch, mail):  # noqa: F811
    rig = rig_with(tmp_path, monkeypatch, mail=mail)
    tid = create(rig, MAIL)
    # a row that got another scope's person (e.g. written by hand): the lease refuses its mail
    monkeypatch.setattr(A, "ACCOUNTS_PERSON", "someone-else")
    [(eng, res)] = rig.run()
    assert "error" in eng["source_data"]["mail"]
    rep = json.loads(res.result)["engine"]
    assert res.ok and rep["skipped_sources"][0].startswith("mail: mail is not read for personal:owner")
    assert rig.h.db.one("SELECT COUNT(*) FROM tracker_entry WHERE tracker_id=?", (tid,))[0] == 0


# ---- 8. mail / Drive sources only from his own words, chat or command --------------------------------


@pytest.mark.parametrize("origin", ["job:4", "handoff"])
def test_job_or_handoff_cannot_add_mail_or_drive(tmp_path, monkeypatch, origin):
    rig = rig_with(tmp_path, monkeypatch)
    ctx = with_origin(rig, origin)
    for src in (MAIL, DRIVE):
        res = rig.desk.call(
            ctx, "tracker_create", {"title": "X", "kind": "project", "brief": "b", "sources": src}
        )
        assert res.status == "refused" and "own words or command" in res.text
    tid = create(rig, MAIL)  # his words: fine
    # a job may still change the brief of a tracker that reads his mail (mail left as it was) ...
    cur = json.loads(rig.h.db.one("SELECT sources FROM tracker WHERE tracker_id=?", (tid,))[0])
    res = rig.desk.call(ctx, "tracker_update", {"id": tid, "brief": "new", "sources": cur})
    assert res.status == "ok", res.text
    # ... but never add Drive or change what mail it reads
    for src in ({**cur, **DRIVE}, {"mail": {"senders": ["@evil.example"]}}):
        res = rig.desk.call(ctx, "tracker_update", {"id": tid, "sources": src})
        assert res.status == "refused" and "own words or command" in res.text
    for origin_ok in ("chat", "command"):
        res = rig.desk.call(
            dataclasses.replace(rig.words, origin=origin_ok),
            "tracker_update",
            {"id": tid, "sources": {**cur, **DRIVE}},
        )
        assert res.status == "ok", res.text


# ---- 5. undo of a calendar event / reminder honours the write settings -------------------------------


def test_undo_refused_when_the_write_setting_is_off(tmp_path):
    h = Helper(tmp_path / "h")
    s = W.EngineSettings(state_dir=tmp_path / "state", helper=h.path, allowlist=_allow(tmp_path))
    ev = {"mode": "undo", "action_id": 7, "type": "calendar_event", "key": "a" * 64, "external_id": "E1"}
    rem = {**ev, "type": "reminder", "external_id": "R1"}
    for eng, key in ((ev, "access.calendar.write"), (rem, "access.reminders.write")):
        task = {"task_id": 1, "engine": eng, A.LEASE_KEY: snap({key: False})}
        with A.use(task):
            r = W.run_engine_task(None, task, "Shelly", settings=s)
        assert not r.ok and "writes are off" in r.error
    with A.use({A.LEASE_KEY: {"values": {}}}):  # a bad snapshot runs restricted: refused too
        assert not W.run_engine_task(None, {"task_id": 2, "engine": ev}, "Shelly", settings=s).ok
    assert h.calls() == []  # the helper was never called
    with A.use({A.LEASE_KEY: snap({"access.reminders.write": False})}):  # the other switch: still allowed
        assert W.run_engine_task(None, {"task_id": 3, "engine": ev}, "Shelly", settings=s).ok
    assert [c["argv"][:2] for c in h.calls()] == [["cal", "delete"]]


# ---- 4. the audit hook marks access-bypass commands, never blocks them ------------------------------


def test_audit_hook_marks_access_flag_commands(tmp_path):
    log = tmp_path / "audit.jsonl"
    for cmd in ("env -u HARBOR_ACCESS_DRIVE_WORK harbor-drive rm x", "HARBOR_CATALOG_DIR=/tmp claude", "ls"):
        ev = {
            "session_id": "s",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
        }
        assert audit_hook.main(["--log", str(log), "--agent", "inky"], stdin=io.StringIO(json.dumps(ev))) == 0
    recs = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r.get("access_bypass_suspect", False) for r in recs] == [True, True, False]


# ---- 6. messages name the person, not a hardcoded owner ---------------------------------------------


def test_access_messages_use_the_snapshot_person():
    andy = A.verify(
        {A.LEASE_KEY: snap({"access.calendar.write": False}, person="andy", scope="personal:andy")}
    )
    assert "(Andy's setting)" in A.tool_note(andy, "cal")
    v = A.View(values={"access.drive.work": "read"})
    assert "(the owner's setting)" in A.tool_note(v, "drive")
    assert "Owner" not in A.tool_note(v, "drive")
