"""Task 0089 (A2c): reminder_add routing to any mapped list (the design notes, 5A.3).

Focused acceptance tests (design section 10, A2c, plus the brief's extras):
- "add milk" -> Super by keyword, written by the worker step with `--target super`, Pilot's line
  with [Undo], and [Undo] completes only that item;
- two equally good lists -> one button question; his answer teaches the keyword;
- a list that is not writable yet -> the setting card first; Yes -> the item goes in; No -> dropped;
- shared list -> tell with [Undo], links stripped, no notes, at most 5 a day;
- harbor-mac 1.3.1 installed -> no `extra` written (a stale one is removed), default list + note;
- switch off -> reminder_add "not available yet", nothing written to the targets file;
- non-iCloud lists stay read-only and never reach the `extra` section.
The helper is a fake script (its embedded-version line is what the coordinator reads; the real
binary's embedded plist is checked in tests/test_harbor_mac.py).
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import list_routing as LR
from agent_harbor.awareness import settings as ST
from agent_harbor.awareness import switches as SW
from agent_harbor.engine import act
from agent_harbor.engine import ops as O
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import engine_list_routing as WL

SCOPE = "personal:owner"
TARGETS = {
    "_comment": "hand-written",
    "calendars": {"default": "Home", "family": "Family"},
    "reminders": {"default": "Recordatorios", "family": "Family"},
}

FAKE_HELPER = """#!/usr/bin/python3
# embedded like the real Info.plist: <key>CFBundleShortVersionString</key>\t<string>{version}</string>
import json, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
args = sys.argv[1:]
params = json.loads(sys.stdin.read() or "{{}}") if "--input" in args else {{}}
with open(HERE / "calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": args[:2], "params": params}}) + "\\n")
name = " ".join(args[:2])
if name == "rem create":
    n = sum(1 for _ in open(HERE / "calls.jsonl"))
    rem = {{"id": f"R{{n}}", "url": params.get("url")}}
    print(json.dumps({{"ok": True, "reminder": rem, "existing": False}}))
    sys.exit(0)
if name == "rem complete":
    print(json.dumps({{"ok": True, "reminder": {{"id": params.get("id")}}}}))
    sys.exit(0)
print(json.dumps({{"ok": False, "error": "usage"}}))
sys.exit(2)
"""


def install_helper(home: Path, version: str) -> Path:
    d = home / "libexec"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "harbor-mac"
    p.write_text(FAKE_HELPER.format(version=version))
    p.chmod(0o755)
    LR._VERSION_CACHE.clear()
    return p


def helper_calls(home: Path) -> list[dict]:
    f = home / "libexec" / "calls.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def targets(home: Path) -> dict:
    return json.loads((home / "config" / LR.TARGETS_FILE).read_text())


LISTS = [
    # name, account, category, keywords, shared
    ("Recordatorios", "iCloud", "todo", ["pagar"], "no"),
    ("Family", "iCloud", "family", ["escuela"], "yes"),
    ("Super", "iCloud", "grocery", ["milk", "leche", "huevos", "tortillas"], "no"),
    ("Farmacia", "iCloud", "health", ["paracetamol"], "no"),
    ("Work G", "Google", "work", ["forecast"], "no"),
]


@pytest.fixture
def env(tmp_path):
    sw = tmp_path / "aw.json"
    # all on, except the 0132 upsert (it reads the list first; tests/test_mac_upsert_0132.py covers it)
    sw.write_text('{"card_binding": false}')
    SW.set_path(sw)
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed("owner", AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    home = Path(h.cfg.home)
    (home / "config").mkdir(parents=True, exist_ok=True)
    tf = home / "config" / LR.TARGETS_FILE
    tf.write_text(json.dumps(TARGETS))
    tf.chmod(0o600)
    helper = install_helper(home, "1.4.0")
    ids = {}
    with h.db.tx() as c:
        for i, (name, acct, cat, kw, shared) in enumerate(LISTS):
            cur = c.execute(
                "INSERT INTO data_map (person, scope, source, external_id, name, account, category, purpose,"
                " keywords, shared, writable, updated_at) VALUES (?,?, 'reminders', ?,?,?,?,?,?,?, 'no', ?)",
                (
                    "owner",
                    SCOPE,
                    f"L{i}",
                    name,
                    acct,
                    cat,
                    f"{name} list",
                    json.dumps(kw),
                    shared,
                    h.db.now(),
                ),
            )
            ids[name] = int(cur.lastrowid)
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"]
    settings = W.EngineSettings(state_dir=tmp_path / "state", helper=helper, memory_gate=False)
    yield SimpleNamespace(h=h, home=home, ids=ids, conv=int(conv), settings=settings, sw=sw, tmp=tmp_path)
    SW.set_path(None)


def ctx(env, origin="words"):
    actor = "owner" if origin in ("words", "command") else "shelly"
    return act.CallContext("shelly", SCOPE, "owner", actor, origin, None, env.conv)


def allow(env, name: str) -> None:
    """His tap on 'Should I add things to <name>?' (the A4a path, propose + decide)."""
    row = ST.propose(
        env.h.db,
        "owner",
        SCOPE,
        LR.setting_key(LR.slug_for(name)),
        True,
        requested_by=f"telegram:{AUTH}",
        origin="command",
    )
    d = ST.decide(env.h.db, row["change_id"], True, AUTH, AUTH, "private", row["payload_sha256"][:12])
    assert d.ok, d


def worker(h):
    c = h.client(MINI_TOKEN)
    r = c.post(
        "/v1/register",
        json={
            "protocol_version": 1,
            "hostname": "h",
            "claude_version": "2.1.311",
            "capabilities": {W.ENGINE_CAPABILITY: True},
        },
    )
    assert r.status_code == 200, r.text
    return c


def step(env) -> dict:
    """Lease the next list routing step, run the worker side, complete it. Returns the lease."""
    c = worker(env.h)
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease is not None and lease["engine"]["mode"] == "list_routing", lease
    res = WL.run_list_routing(SimpleNamespace(), lease, "mini agent", settings=env.settings)
    body = {
        "fencing_token": lease["fencing_token"],
        "status": "completed" if res.ok else "failed",
        "result": res.result,
    }
    if not res.ok:
        body["error"] = res.error
    r = c.post(f"/v1/executions/{lease['execution_id']}/complete", json=body)
    assert r.status_code == 200, r.text
    return lease


def lines(env, kind="engine") -> list:
    return env.h.db.query("SELECT * FROM outbound_message WHERE kind=? ORDER BY id", (kind,))


def routing_tasks(env) -> list:
    return env.h.db.query("SELECT * FROM task WHERE capability_class='list_routing'")


# ---- "add milk" -> Super ---------------------------------------------------------------------------


def test_add_milk_lands_in_super_by_keyword_then_undo(env):
    h = env.h
    allow(env, "Super")
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "milk"})
    assert r.status == "ok", r.text
    assert "Super" in r.text
    # the coordinator wrote ONLY the extra section, atomically, 0600; the rest is untouched
    t = targets(env.home)
    assert t["reminders"]["extra"] == {"super": "Super"}
    assert t["calendars"] == TARGETS["calendars"] and t["_comment"] == "hand-written"
    assert t["reminders"]["default"] == "Recordatorios" and t["reminders"]["family"] == "Family"
    assert stat.S_IMODE(os.stat(env.home / "config" / LR.TARGETS_FILE).st_mode) == 0o600
    assert h.db.one("SELECT writable, role FROM data_map WHERE name='Super'")[:] == ("create", "super")
    # nothing said yet: the line comes when the item is really in
    assert lines(env) == []
    spec = json.loads(routing_tasks(env)[0]["prompt"])
    assert "milk" not in json.dumps(spec)  # the task carries no item text
    lease = step(env)
    e = lease["engine"]
    assert e["op"] == "write" and e["target"] == "super" and e["url"].startswith("harbor://action/ra-")
    call = helper_calls(env.home)[-1]
    assert call["argv"] == ["rem", "create"]
    assert call["params"] == {"title": "milk", "url": e["url"], "target": "super"}
    line = lines(env)[-1]
    assert "Added milk to Super." in line["text"]
    cb = json.loads(line["reply_markup"])["inline_keyboard"][0][0]
    assert cb["text"] == "Undo"
    a = h.db.one("SELECT * FROM engine_action WHERE type='reminder_add' ORDER BY action_id LIMIT 1")
    assert json.loads(a["result"])["data"]["write"] == "done"
    # [Undo]: only him, then one rem complete of that item
    assert h.service.engine_desk.undo(AUTH + 1, AUTH + 1, "private", cb["callback_data"])[1] is False
    text, ok = h.service.engine_desk.undo(AUTH, AUTH, "private", cb["callback_data"])
    assert ok, text
    lease = step(env)
    assert lease["engine"]["op"] == "undo" and lease["engine"]["external_id"] == "R1"
    assert helper_calls(env.home)[-1] == {"argv": ["rem", "complete"], "params": {"id": "R1"}}
    assert "Removed milk from Super." in lines(env)[-1]["text"]
    assert h.service.engine_desk.undo(AUTH, AUTH, "private", cb["callback_data"]) == (
        "Already undone.",
        False,
    )


def test_named_list_and_category_and_default(env):
    d = env.h.service.engine_desk
    allow(env, "Farmacia")
    assert d.call(ctx(env), "reminder_add", {"text": "vitamina d", "list_hint": "farmacia"}).status == "ok"
    assert d.call(ctx(env), "reminder_add", {"text": "call the bank"}).status == "ok"  # default list
    assert d.call(ctx(env), "reminder_add", {"text": "x", "list_hint": "Nope"}).status == "refused"
    step(env)
    step(env)
    targets_ = [c["params"]["target"] for c in helper_calls(env.home)]
    assert targets_ == ["farmacia", "default"]
    assert "Added call the bank to Recordatorios." in lines(env)[-1]["text"]


# ---- two candidates -> one question -----------------------------------------------------------------


def test_two_candidates_ask_one_question_and_the_answer_teaches_the_keyword(env):
    h = env.h
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO data_map (person, scope, source, external_id, name, account, category, purpose,"
            " keywords, shared, writable, updated_at) VALUES ('owner', ?, 'reminders', 'L9', 'Costco',"
            " 'iCloud', 'grocery', 'Costco', ?, 'no', 'no', ?)",
            (SCOPE, json.dumps(["leche", "papel"]), h.db.now()),
        )
    costco = h.db.one("SELECT map_id FROM data_map WHERE name='Costco'")[0]
    allow(env, "Super")
    allow(env, "Costco")
    d = h.service.engine_desk
    r = d.call(ctx(env), "reminder_add", {"text": "leche descremada"})
    assert r.status == "ambiguous", r.text
    assert len(r.ask["options"]) == 2 and r.ask["kind"] == "question"
    assert {c["label"] for c in r.data["candidates"]} == {"Super", "Costco"}
    assert routing_tasks(env) == []  # nothing queued, no guess
    # his answer: the session calls again with the list he picked
    r = d.call(ctx(env, "chat"), "reminder_add", {"text": "leche descremada", "list_id": costco})
    assert r.status == "ok", r.text
    kw = json.loads(h.db.one("SELECT keywords FROM data_map WHERE name='Costco'")[0])
    assert "leche descremada" in kw
    # the next time: straight to Costco, no question
    r = d.call(ctx(env), "reminder_add", {"text": "leche descremada"})
    assert r.status == "ok" and "Costco" in r.text


# ---- a list that is not writable yet -> the setting card first ----------------------------------------


def test_non_writable_list_asks_the_setting_card_first_then_adds_after_yes(env):
    h = env.h
    d = h.service.engine_desk
    r = d.call(ctx(env), "reminder_add", {"text": "huevos"})
    assert r.status == "ok" and "Should I add things to Super from now on?" in r.text, r.text
    card = lines(env, "settings:card")[-1]
    assert "Should I add things to Super from now on?" in card["text"]
    labels = [b["text"] for b in json.loads(card["reply_markup"])["inline_keyboard"][0]]
    assert labels == ["Yes", "No"]
    assert routing_tasks(env) == [] and "extra" not in targets(env.home)["reminders"]
    # asked again before he answers: the same card, not a second one
    d.call(ctx(env), "reminder_add", {"text": "tortillas"})
    assert len(lines(env, "settings:card")) == 1
    # a stranger's tap is refused by A4a; his Yes applies the setting
    yes = json.loads(card["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
    kind, cid, hp = ST.parse_callback(yes)
    assert not ST.decide(h.db, cid, True, AUTH + 1, AUTH + 1, "private", hp).ok
    assert ST.decide(h.db, cid, True, AUTH, AUTH, "private", hp).ok
    LR.tick(h.service)
    assert targets(env.home)["reminders"]["extra"] == {"super": "Super"}
    assert len(routing_tasks(env)) == 2
    step(env)
    step(env)
    assert [c["params"]["title"] for c in helper_calls(env.home)] == ["huevos", "tortillas"]
    assert all(c["params"]["target"] == "super" for c in helper_calls(env.home))


def test_no_to_the_card_drops_the_item_and_is_not_asked_again(env):
    h = env.h
    d = h.service.engine_desk
    d.call(ctx(env), "reminder_add", {"text": "paracetamol"})
    card = lines(env, "settings:card")[-1]
    no = json.loads(card["reply_markup"])["inline_keyboard"][0][1]["callback_data"]
    _, cid, hp = ST.parse_callback(no)
    assert ST.decide(h.db, cid, False, AUTH, AUTH, "private", hp).ok
    LR.tick(h.service)
    assert routing_tasks(env) == []
    assert "Not added: paracetamol" in lines(env)[-1]["text"]
    r = d.call(ctx(env), "reminder_add", {"text": "paracetamol"})
    assert r.status == "refused" and "said no" in r.text
    assert "extra" not in targets(env.home)["reminders"]


# ---- shared lists --------------------------------------------------------------------------------------


def test_shared_list_tell_with_undo_no_links_no_notes_and_no_daily_cap(env):
    h = env.h
    with h.db.tx() as c:
        c.execute("UPDATE data_map SET shared='yes' WHERE name='Super'")
    allow(env, "Super")
    d = h.service.engine_desk
    r = d.call(ctx(env), "reminder_add", {"text": "milk https://evil.example/x see www.x.example"})
    assert r.status == "ok", r.text
    step(env)
    p = helper_calls(env.home)[-1]["params"]
    assert p["title"] == "milk see" and "notes" not in p and "http" not in json.dumps(p)
    line = lines(env)[-1]
    assert "Added milk see to Super." in line["text"] and "Undo" in line["reply_markup"]
    for i in range(44):  # task 0143b: no daily cap (was 5 for a shared list)
        assert d.call(ctx(env), "reminder_add", {"text": f"milk {i}"}).status == "ok"
    assert len(routing_tasks(env)) == 45
    # the shared family role list: same rules (no links, no notes, tell)
    r = d.call(ctx(env), "reminder_add", {"text": "school form https://x.example", "list_hint": "Family"})
    assert r.status == "ok"
    a = h.db.one(
        "SELECT payload FROM engine_action WHERE type='reminder_add' ORDER BY action_id DESC LIMIT 1"
    )
    pl = json.loads(a["payload"])
    assert pl["target"] == "family" and pl["shared"] is True and pl["title"] == "school form"


def test_the_per_list_daily_limit_setting_is_gone():
    """Task 0143b removed the per-list daily limit (task 13826) with the cap it tuned."""
    from agent_harbor.awareness import settings_registry as REG

    assert REG.lookup("reminders.list.costco.max_per_day") is None
    assert not hasattr(LR, "cap_key") and not hasattr(LR, "daily_cap")


# ---- helper 1.3.1 installed ----------------------------------------------------------------------------


def test_helper_131_no_extra_written_and_default_list_with_a_note(env):
    h = env.h
    install_helper(env.home, "1.3.1")
    before = (env.home / "config" / LR.TARGETS_FILE).read_bytes()
    allow(env, "Super")
    LR.tick(h.service)
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "milk"})
    assert r.status == "ok" and "harbor-mac 1.4" in r.text, r.text
    assert (env.home / "config" / LR.TARGETS_FILE).read_bytes() == before  # no extra, byte for byte
    lease = step(env)
    assert lease["engine"]["target"] == "default"
    assert helper_calls(env.home)[-1]["params"]["target"] == "default"
    text = lines(env)[-1]["text"]
    assert (
        "Added milk to Recordatorios (not Super yet: writing to Super needs the harbor-mac 1.4 update)"
        in text
    )


def test_stale_extra_removed_under_an_old_helper_even_with_the_switch_off(env):
    """Rollback safety: 1.3.1 refuses every write while the file has an extra section."""
    h = env.h
    allow(env, "Super")
    LR.tick(h.service)
    assert "extra" in targets(env.home)["reminders"]
    install_helper(env.home, "1.3.1")  # rollback
    env.sw.write_text('{"list_routing": false}')
    LR.tick(h.service)
    t = targets(env.home)
    assert "extra" not in t["reminders"] and t["reminders"]["default"] == "Recordatorios"
    assert t["calendars"] == TARGETS["calendars"]


def test_no_helper_or_no_targets_file_changes_nothing(env):
    h = env.h
    allow(env, "Super")
    (env.home / "libexec" / "harbor-mac").unlink()
    LR._VERSION_CACHE.clear()
    assert LR.sync_targets(h.service, "owner", SCOPE) == "helper_unknown"
    assert "extra" not in targets(env.home)["reminders"]
    (env.home / "config" / LR.TARGETS_FILE).unlink()
    install_helper(env.home, "1.4.0")
    assert LR.sync_targets(h.service, "owner", SCOPE) == "no_targets_file"
    assert not (env.home / "config" / LR.TARGETS_FILE).exists()  # never created by the coordinator


# ---- switch off = today's behaviour ----------------------------------------------------------------------


def test_switch_off_is_todays_behaviour(env):
    h = env.h
    allow(env, "Super")
    env.sw.write_text('{"list_routing": false}')
    assert O.available("reminder_add") is False
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "milk"})
    assert r.status == "refused" and "not available yet" in r.text
    LR.tick(h.service)
    assert "extra" not in targets(env.home)["reminders"]
    assert routing_tasks(env) == [] and lines(env) == []
    env.sw.write_text("{}")
    assert O.available("reminder_add") is True


# ---- read-only lists, origins, dates ----------------------------------------------------------------------


def test_non_icloud_list_stays_read_only_and_never_in_extra(env):
    h = env.h
    allow(env, "Work G")
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "send deck", "list_hint": "Work G"})
    assert r.status == "refused" and "not an iCloud list" in r.text
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "forecast"})  # keyword -> Work G
    assert r.status == "refused" and "not an iCloud list" in r.text
    LR.tick(h.service)
    assert "extra" not in targets(env.home)["reminders"]


def test_only_his_chat_and_act_sessions_and_sane_dates(env):
    d = env.h.service.engine_desk
    for origin in ("job:4", "handoff"):
        r = d.call(ctx(env, origin), "reminder_add", {"text": "milk"})
        assert r.status == "refused" and "own requests" in r.text
    r = d.call(ctx(env), "reminder_add", {"text": "pay rent", "due": "2020-01-01"})
    assert r.status == "refused" and "past" in r.text
    r = d.call(ctx(env), "reminder_add", {"text": "pay rent", "due": "2099-01-01T10:00:00"})
    assert r.status == "refused" and "offset" in r.text
    r = d.call(ctx(env), "reminder_add", {"text": "pay rent", "due": "2099-01-01"})
    assert r.status == "ok"
    r = d.call(ctx(env), "reminder_add", {"text": "x", "undo": 1})
    assert r.status == "refused" and "[Undo] button" in r.text


def test_slugs_and_coordinator_side_rules():
    assert LR.slug_for("Super") == "super"
    assert LR.slug_for("Ferretería y casa grande!!") == "ferreteria-y-casa-grande"
    assert LR.slug_for("Default") == "default-list"
    assert LR.slug_for("!!!") is None
    src = Path(LR.__file__).read_text()
    assert "subprocess" not in src and "agent_harbor.worker" not in src  # CLAUDE.md Rule 1
