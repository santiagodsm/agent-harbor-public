"""Task 0085 (A4b): access and autonomy settings with enforcement (the design notes, 10).

"Make work Drive read only" by tap: the lease carries the snapshot and its hash, the worker checks
it, the Drive wrapper refuses writes on the work account and still reads. `off` removes the tool
from the session. `autonomy.send_reply silent` is refused by the registry, and risky types stay
`ask` even when a (forged) snapshot says otherwise. Off in engine-connectors.json beats on in the
settings. No rows = today's behaviour exactly. Nothing here depends on the risky-actions hook.
"""

from __future__ import annotations

import io
import json
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from phase1_helpers import AUTH
from test_email_path import Claude, Helper, _allow, _switch, items2, pol
from test_mail_store import ACC, Store
from test_settings_a4a import SC, P, approve, prop, seeded, words_ctx

from agent_harbor.awareness import access as A
from agent_harbor.awareness import settings as S
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.engine import executor as X
from agent_harbor.engine import tool_cli
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import session

ROOT = Path(__file__).resolve().parents[1]
REMINDER = {"type": "reminder", "item": "m1", "title": "Send bill", "when": "2026-11-08"}
EVENT = {"type": "calendar_event", "item": "m1", "title": "Due", "start": "2026-11-15", "all_day": True}
SEND = {"type": "send_reply", "item": "m1", "subject": "Re", "body": "Here it is"}
ASK = {"type": "ask", "item": "m1", "question": "Pay it?"}


@pytest.fixture(autouse=True)
def _unbind():
    yield
    S.unbind()


def chat_lease(h) -> dict:
    if h.db.agent("mini-worker") is None:
        h.db.register_agent("mini-worker", "mini-worker", "h", "darwin", 1, "2.1.311", {})
    conv = int(h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
    tid = h.db.create_task(conv, "hi", "mini-worker")
    lease = h.db.lease_next("mini-worker", 600)
    assert lease is not None and lease["task_id"] == tid
    return lease


def set_(h, key, value):
    assert approve(h, prop(h, key, value)).ok


def prepare(h, task) -> session.Session:
    cfg = h.worker_cfg(agent_name="shelly", catalog_dir=ROOT)
    return session.prepare(cfg, task, reader=lambda service: "")


def tools(s: session.Session) -> set[str]:
    return {n for n, _ in s.cli_tools}


def snap(values: dict, person=P, scope=SC) -> dict:
    """A snapshot with a valid hash (what a coordinator, or a forger who knows the format, sends)."""
    return {"person": person, "scope": scope, "values": values, "sha256": A.digest(person, scope, values)}


# ---- "make work Drive read only" end to end ----------------------------------------------------------


async def test_work_drive_read_only_by_tap_blocks_writes_and_keeps_reads(tmp_path, monkeypatch, capsys):
    h = seeded(tmp_path)
    await h.start()
    res = h.service.engine_desk.call(
        words_ctx(h), "setting_propose", {"key": "access.drive.work", "value": "read"}
    )
    assert res.status != "refused", res.text
    row = h.db.query("SELECT * FROM setting_change WHERE key='access.drive.work'")[0]
    assert "work Drive access from full to read" in S.card_text(h.db, row)
    assert S.effective(h.db, P, SC, "access.drive.work") == "full"  # nothing until his tap
    assert approve(h, row).ok
    lease = chat_lease(h)
    sn = lease[A.LEASE_KEY]
    assert sn["person"] == P and sn["scope"] == SC and len(sn["sha256"]) == 64
    assert sn["values"]["access.drive.work"] == "read" and sn["values"]["access.drive.personal"] == "full"
    assert sn["sha256"] == A.digest(P, SC, sn["values"])
    s = prepare(h, lease)
    assert s.env["HARBOR_ACCESS_DRIVE_WORK"] == "read" and "HARBOR_ACCESS_DRIVE_PERSONAL" not in s.env
    desc = dict(s.cli_tools)["drive"]  # the tool stays (personal is full); the model is told
    assert "work account read" in desc

    # the wrapper honours the flag (in process: the same code the zsh wrapper execs)
    cs = tmp_path / "cs"
    (cs / f"GoogleDrive-{tool_cli.DRIVE_ACCOUNT}" / "My Drive").mkdir(parents=True)
    work = cs / f"GoogleDrive-{tool_cli.DRIVE_ACCOUNTS['work']}" / "My Drive"
    work.mkdir(parents=True)
    (work / "plan.txt").write_text("the plan")
    monkeypatch.setenv("HARBOR_CLOUDSTORAGE", str(cs))
    for k, v in s.env.items():
        if k.startswith("HARBOR_ACCESS_"):
            monkeypatch.setenv(k, v)

    def run(*args) -> tuple[int, dict]:
        code = tool_cli.main(["drive", *args])
        return code, json.loads(capsys.readouterr().out)

    for cmd in (
        ["write", "My Drive/x.txt"],
        ["mkdir", "My Drive/New"],
        ["rm", "My Drive/plan.txt"],
        ["mv", "My Drive/plan.txt", "My Drive/p2.txt"],
    ):
        code, out = run(*cmd, "--account", "work")
        assert code == 4 and out["error"] == "refused" and "read only" in out["message"], cmd
    assert (work / "plan.txt").read_text() == "the plan" and not (work / "New").exists()
    code, out = run("read", "My Drive/plan.txt", "--account", "work")
    assert code == 0 and "the plan" in out["text"]
    assert run("ls", "--account", "work")[0] == 0
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"hi")))
    assert run("write", "My Drive/ok.txt")[0] == 0  # personal stays full
    code, out = run("accounts")
    assert {a["name"]: a["access"] for a in out["accounts"]} == {"personal": "full", "work": "read"}

    # undo: back to full, no flag in the next session
    assert S.undo(h.db, row["change_id"], AUTH, AUTH, "private", row["payload_sha256"][:12]).ok
    s2 = prepare(h, chat_lease(h))
    assert not any(k.startswith("HARBOR_ACCESS_") for k in s2.env)


def test_drive_off_and_unknown_level_in_the_wrapper(tmp_path, monkeypatch, capsys):
    cs = tmp_path / "cs"
    (cs / f"GoogleDrive-{tool_cli.DRIVE_ACCOUNTS['work']}" / "My Drive").mkdir(parents=True)
    monkeypatch.setenv("HARBOR_CLOUDSTORAGE", str(cs))
    monkeypatch.setenv("HARBOR_ACCESS_DRIVE_WORK", "off")
    assert tool_cli.main(["drive", "ls", "--account", "work"]) == 4
    assert "is off (the owner's setting" in json.loads(capsys.readouterr().out)["message"]
    monkeypatch.setenv("HARBOR_ACCESS_DRIVE_WORK", "garbage")  # unknown: read only (fail closed)
    assert tool_cli.main(["drive", "mkdir", "My Drive/x", "--account", "work"]) == 4
    capsys.readouterr()
    assert tool_cli.main(["drive", "ls", "--account", "work"]) == 0


# ---- off: the tool is not in the session -------------------------------------------------------------


async def test_off_removes_tools_from_the_session(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    before = prepare(h, chat_lease(h))
    assert {"drive", "cal", "reminders", "contacts-write"} <= tools(before)
    set_(h, "access.drive.work", "off")
    assert "drive" in tools(prepare(h, chat_lease(h)))  # personal still on
    set_(h, "access.drive.personal", "off")
    set_(h, "tools.cal.enabled", False)
    set_(h, "access.contacts.write", False)
    set_(h, "access.reminders.write", False)
    s = prepare(h, chat_lease(h))
    names = tools(s)
    assert "drive" not in names and "cal" not in names and "contacts-write" not in names
    assert "reminders" in names and "contacts" in names  # read side stays
    path = session.apply_env({"PATH": "/usr/bin"}, s)["PATH"]
    assert "tools/drive/bin" not in path and "tools/cal/bin" not in path
    assert s.env["HARBOR_ACCESS_REMINDERS"] == "read" and s.env["HARBOR_ACCESS_CONTACTS"] == "read"
    assert "read only" in dict(s.cli_tools)["reminders"]


@pytest.mark.parametrize(
    "wrapper, var, refused, allowed",
    [
        (
            "cal/bin/harbor-cal",
            "HARBOR_ACCESS_CALENDAR",
            ["create", "update", "delete"],
            ["calendars", "events"],
        ),
        (
            "reminders/bin/harbor-reminders",
            "HARBOR_ACCESS_REMINDERS",
            ["create", "complete", "update"],
            ["lists", "list"],
        ),
        (
            "contacts-write/bin/harbor-contacts-edit",
            "HARBOR_ACCESS_CONTACTS",
            ["add", "update"],
            ["get", "find", "hash"],
        ),
    ],
)
def test_helper_wrappers_refuse_writes_when_read(tmp_path, wrapper, var, refused, allowed):
    """The zsh wrappers: write subcommands exit 4 before the helper; reads go on (here to the
    'helper missing' exit 3, since HOME has no helper)."""
    exe = ROOT / "tools" / wrapper
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", var: "read"}

    def run(cmd, e=env):
        p = subprocess.run([str(exe), cmd], capture_output=True, env=e, timeout=20)
        return p.returncode, p.stdout

    for cmd in refused:
        code, out = run(cmd)
        assert code == 4 and json.loads(out)["error"] == "refused", cmd
    for cmd in allowed:
        assert run(cmd)[0] == 3, cmd
    no_flag = {k: v for k, v in env.items() if k != var}
    assert run(refused[0], no_flag)[0] == 3  # no flag: as before (straight to the helper)


# ---- registry ---------------------------------------------------------------------------------------


async def test_registry_refuses_risky_autonomy_and_unenforced_keys(tmp_path):
    for key, value, why in (
        ("autonomy.send_reply", "silent", "always asks you first"),
        ("autonomy.ask", "silent", "always asked"),
        ("autonomy.matter_open", "silent", "cannot be changed"),
        ("autonomy.reminder", "ask", "must be one of silent, tell"),
        ("autonomy.pay_bill", "silent", "not an action type"),
        ("tools.engine.enabled", False, "cannot be turned off"),
        ("tools.ask.enabled", "off", "cannot be turned off"),
        ("access.mail.accounts", ["a@b.c"], "not enforced yet"),
        ("access.drive.work", "readonly", "must be one of full, read, off"),
    ):
        with pytest.raises(ValueError, match=why):
            S.check(key, value)
    assert S.check("autonomy.reminder", "tell") == "tell"
    assert S.check("access.drive.work", "Read") == "read"
    assert S.check("tools.drive.enabled", "off") is False
    h = seeded(tmp_path)
    await h.start()
    res = h.service.engine_desk.call(
        words_ctx(h), "setting_propose", {"key": "autonomy.send_reply", "value": "silent"}
    )
    assert res.status == "refused" and "always asks you first" in res.text
    assert h.db.one("SELECT COUNT(*) FROM setting_change")[0] == 0


# ---- executor ---------------------------------------------------------------------------------------


def view(**values) -> A.View:
    return A.View(values={k.replace("__", "."): v for k, v in values.items()}, present=True)


def levels(ds) -> list[tuple[str, str]]:
    return [(d.type, d.level) for d in ds]


def test_setup_file_off_beats_settings_on_and_settings_off_defers():
    props = [REMINDER, EVENT]
    on = view(access__reminders__write=True, access__calendar__write=True)
    # the file (Policy.reminder_writes / calendar_writes) is off: settings on change nothing
    ds = X.decide(props, items2(), pol(reminder_writes=False, calendar_writes=False, access=on))
    assert levels(ds) == [("reminder", "defer"), ("calendar_event", "defer")]
    assert "permissions session" in ds[0].reason
    # the file on, his setting off: deferred with the setting named
    off = view(access__reminders__write=False, access__calendar__write=False)
    ds = X.decide(props, items2(), pol(reminder_writes=True, calendar_writes=True, access=off))
    assert levels(ds) == [("reminder", "defer"), ("calendar_event", "defer")]
    assert "access.reminders.write" in ds[0].reason and "access.calendar.write" in ds[1].reason
    # both on: as today
    ds = X.decide(props, items2(), pol(reminder_writes=True, calendar_writes=True, access=on))
    assert levels(ds) == [("reminder", "silent"), ("calendar_event", "silent")]


def test_autonomy_from_the_lease_and_risky_types_stay_ask():
    forged = snap(
        {
            "autonomy.send_reply": "silent",
            "autonomy.ask": "silent",
            "autonomy.reminder": "tell",
            "autonomy.calendar_event": "tell",
        }
    )
    v = A.verify({"task_id": 1, A.LEASE_KEY: forged})
    assert v.ok and "autonomy.send_reply" not in v.values  # the worker's own registry check drops it
    raw = A.View(values=forged["values"], present=True)  # even unfiltered, decide keeps them ask
    for vv in (v, raw):
        ds = X.decide([REMINDER, EVENT, SEND, ASK], items2(), pol(calendar_writes=True, access=vv))
        assert levels(ds) == [
            ("reminder", "tell"),
            ("calendar_event", "tell"),
            ("send_reply", "ask"),
            ("ask", "ask"),
        ]
        for d in ds:
            assert d.level in X.allowed_levels(d.type)  # the coordinator accepts every one
    fam = {**REMINDER, "target": "family"}
    ds = X.decide([fam], items2(), pol(access=view(autonomy__reminder="silent")))
    assert levels(ds) == [("reminder", "tell")]  # a family write is never silent
    for typ in X.POLICY:
        assert X.level_for(typ, raw) in X.allowed_levels(typ)
    # task 0099 (N0): + the mail actions and texts types (their executors arrive with X1 / M2)
    night = {"mail_junk", "mail_block", "mute_chat", "mark_handled", "mail_delete", "text_reply"}
    assert REG.RISKY_TYPES == {t for t, lv in X.POLICY.items() if lv == "ask"} | {"mail_delete", "text_reply"}
    assert set(REG.AUTONOMY_CHOICES) | set(REG.AUTONOMY_FIXED) == set(X.POLICY) | night


def test_snapshot_hash_checked_by_the_worker(tmp_path):
    from phase1_helpers import Harness

    good = snap({"access.drive.work": "read"})
    assert A.verify({"settings": good}).ok
    assert A.verify({}) is A.DEFAULT  # no snapshot (older coordinator): today
    tampered = {**good, "values": {"access.drive.work": "full"}}
    for bad in (tampered, {**good, "sha256": "0" * 64}, {"values": "x"}, "nope", {**good, "person": None}):
        v = A.verify({"task_id": 3, A.LEASE_KEY: bad})
        assert not v.ok and v.values == A.RESTRICTED
    h = Harness(tmp_path)
    s = session.prepare(
        h.worker_cfg(agent_name="shelly", catalog_dir=ROOT),
        {"task_id": 3, "settings": tampered},
        reader=lambda service: "",
    )
    assert s.env["HARBOR_ACCESS_DRIVE_WORK"] == "read" and s.env["HARBOR_ACCESS_DRIVE_PERSONAL"] == "read"
    assert s.env["HARBOR_ACCESS_CALENDAR"] == "read" and "contacts-write" not in tools(s)
    assert any("hash does not match" in w for w in s.warnings)
    with A.use({"settings": tampered}):  # an engine step with a bad snapshot: no writes
        ds = X.decide([REMINDER], items2(), pol(reminder_writes=True))
    assert levels(ds) == [("reminder", "defer")]


# ---- defaults: today's behaviour exactly -------------------------------------------------------------


async def test_no_rows_means_todays_behaviour_exactly(tmp_path, monkeypatch):
    # task 0107: the mini-only browser tool loads only with a verified person (the snapshot), so
    # it is kept out of this with/without-snapshot comparison (not on a browser machine)
    monkeypatch.setenv("HARBOR_MACHINE", "no-browser")
    h = seeded(tmp_path)
    await h.start()
    lease = chat_lease(h)
    assert lease[A.LEASE_KEY]["values"] == {
        "access.drive.personal": "full",
        "access.drive.work": "full",
        "access.calendar.write": True,
        "access.reminders.write": True,
        "access.contacts.write": True,
    }
    without = {k: v for k, v in lease.items() if k != A.LEASE_KEY}
    a, b = prepare(h, lease), prepare(h, without)
    assert a.argv == b.argv and a.env == b.env and a.cli_tools == b.cli_tools and a.warnings == b.warnings
    props = [REMINDER, EVENT, SEND, ASK, {"type": "draft_reply", "item": "m1", "body": "Thanks"}]
    base = X.decide(props, items2(), pol(calendar_writes=True))
    with A.use(lease):
        assert X.decide(props, items2(), pol(calendar_writes=True)) == base
    assert X.decide(props, items2(), pol(calendar_writes=True, access=A.verify(lease))) == base


# ---- the worker's engine step reads the lease ---------------------------------------------------------


def test_worker_engine_step_follows_the_lease_settings(tmp_path):
    """The real email step (as test_email_path): with his reminder writes off the helper is never
    called; with autonomy.reminder tell the reminder is made and announced."""
    from agent_harbor.worker.settings import WorkerConfig

    st = Store(tmp_path / "Mail")
    st.add(ACC, "INBOX", "<n1@x>", received=time.time() - 60, subject="Claim 4471", body="please")
    when = (date.today() + timedelta(days=10)).isoformat()

    def run(name, values) -> tuple[list, list]:
        h = Helper(tmp_path / name / "h")
        h.set({"rem create": {"code": 0, "out": {"ok": True, "reminder": {"id": "R9"}}}})
        cl = Claude(tmp_path / name / "c")
        cl.answer(
            {
                "items": [{"item": "m1", "relevance": "act", "summary": "Needs the bill"}],
                "proposals": [{"type": "reminder", "item": "m1", "title": "Send bill", "when": when}],
            }
        )
        s = W.EngineSettings(
            state_dir=tmp_path / name / "state",
            helper=h.path,
            allowlist=_allow(tmp_path),
            mail_root=st.root,
            memory_gate=False,
            connectors=_switch(tmp_path, reminders=True),
        )
        eng = {
            "mode": "watch",
            "job_id": 1,
            "run_id": 1,
            "config": {"accounts": [ACC]},
            "cursor": {"last_rowid": 0, "file_id": None, "since": None},
            "seen": [],
            "connectors": {},
        }
        task = {"task_id": 5, "engine": eng, A.LEASE_KEY: snap(values)}
        with A.use(task):
            res = W.run_engine_task(WorkerConfig(claude_bin=str(cl.path)), task, "Shelly", settings=s)
        assert res.ok, res.error
        rep = json.loads(res.result)["engine"]
        return [(d["type"], d["level"]) for d in rep["decisions"]], [c["argv"][:2] for c in h.calls()]

    assert run("off", {"access.reminders.write": False}) == ([("reminder", "defer")], [])
    # the WP3 upsert reads the list first (integration 0138: tests run with production switches)
    assert run("tell", {"autonomy.reminder": "tell"}) == (
        [("reminder", "tell")],
        [["rem", "list"], ["rem", "create"]],
    )


def test_daemon_wraps_engine_steps_in_the_lease_view():
    src = (ROOT / "src/agent_harbor/worker/daemon.py").read_text()
    # web step, email step and (task 0094) the A2c list routing step
    assert src.count("with access.use(task):") == 3
