"""Task 0074: agents build their own tools and skills (worker/personal_tools.py, tools/harbor-tools).

Load into the next session with no review, validation, broken entries skipped with a warning the
agent sees, no shadowing of built-ins, enable/disable, the harbor-tools CLI, the approval-bound
paths check (risky rules 9-11), and the /status full listing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from phase1_helpers import MACBOOK_TOKEN, MINI_TOKEN, Harness

from agent_harbor.worker import ask_park, catalog, personal_tools, session

ROOT = Path(__file__).resolve().parent.parent
HARBOR_TOOLS = ROOT / "tools" / "harbor-tools" / "bin" / "harbor-tools"


def cli(base: Path, *args: str, agent: str = "shelly") -> tuple[int, dict]:
    """Run the real harbor-tools wrapper the way a session does (env from session.prepare)."""
    env = {
        **os.environ,
        "HARBOR_AGENT_TOOLS_DIR": str(base),
        "HARBOR_TOOLS_AGENT": agent,
        "HARBOR_TOOLS_PYTHON": sys.executable,
    }
    p = subprocess.run([str(HARBOR_TOOLS), *args], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, json.loads(p.stdout)


def make_cli(base: Path, dirname: str, body: str = 'print -r -- \'{"ok": true}\'', exe: str | None = None,
             **manifest) -> Path:
    name = dirname
    d = base / "tools" / dirname
    (d / "bin").mkdir(parents=True)
    m = {"name": name, "description": f"{name} desc", "version": "0.1.0", "type": "cli", **manifest}
    (d / "manifest.json").write_text(json.dumps(m))
    f = d / "bin" / (exe or name)
    f.write_text("#!/bin/zsh\n" + body + "\n")
    f.chmod(0o755)
    return d


def prepare(h: Harness, agent: str = "shelly", kind: str = "chat", **task):
    cfg = h.worker_cfg(agent_name=agent)
    return cfg, session.prepare(cfg, {"task_id": 7, "execution_id": 1, "kind": kind, **task},
                                reader=lambda _s: "")


def agent_base(h: Harness, agent: str = "shelly") -> Path:
    return personal_tools.agent_dir(h.tmp / "worker-state" / "agent-tools", agent)


# ---- loading into the next session -----------------------------------------------------------------


def test_new_tools_of_every_kind_load_in_the_next_session(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    for name, kind in (("mail-html", "cli"), ("notes", "mcp"), ("tips", "skill")):
        code, out = cli(base, "new", name, "--kind", kind, "-d", f"my {name}")
        assert code == 0 and out["ok"], out
    _cfg, s = prepare(h)
    try:
        assert {n for n, _k, _d in s.personal_tools} == {"mail-html", "notes", "tips"}
        assert s.personal_problems == []
        # cli: its bin/ at the END of PATH, never in front of the system or the catalog
        env = session.apply_env({"PATH": "/usr/bin:/bin"}, s)
        parts = env["PATH"].split(os.pathsep)
        assert parts[-1] == str((base / "tools" / "mail-html" / "bin").resolve())
        assert parts.index("/usr/bin") < len(parts) - 1
        assert all("mail-html" not in p for p in s.env.get("PATH", "").split(os.pathsep))
        # mcp: in the generated --mcp-config with the venv Python and its own server.py
        assert "notes" in s.mcp_servers
        mcp = json.loads(s.argv[s.argv.index("--mcp-config") + 1])["mcpServers"]["notes"]
        assert mcp["command"] == sys.executable and mcp["args"][1].endswith("/tools/notes/server.py")
        # skill: staged like a catalog skill
        assert "tips" in s.skills and (s.session_dir / ".claude" / "skills" / "tips" / "SKILL.md").is_file()
        # what harbor-tools needs in the session
        assert s.env["HARBOR_AGENT_TOOLS_DIR"] == str(base)
        assert s.env["HARBOR_TOOLS_AGENT"] == "shelly" and s.env["HARBOR_TOOLS_PYTHON"] == sys.executable
        # the brief: built-in harbor-tools, own tools, and the standing instruction
        assert "harbor-tools" in {n for n, _ in s.cli_tools}
        brief = session.tools_brief(s)
        assert "- mail-html (cli): my mail-html" in brief
        assert "You can and should build the tools you need" in brief
        assert "Never answer that you cannot build tools" in brief
        assert "approval-bound paths (sending mail, contacts edits)" in brief
        assert "dev_request" in brief and "Never ask him to type /dev" in brief  # 0142
    finally:
        s.cleanup()


def test_scaffolded_cli_and_mcp_actually_run(tmp_path):
    base = tmp_path / "shelly"
    cli(base, "new", "x-tool", "--kind", "cli")
    cli(base, "new", "x-mcp", "--kind", "mcp")
    out = subprocess.run([str(base / "tools/x-tool/bin/x-tool"), "go"], capture_output=True, text=True)
    assert json.loads(out.stdout) == {"ok": True}
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "hello", "arguments": {"who": "S"}}},
    ]
    p = subprocess.run([sys.executable, "-I", str(base / "tools/x-mcp/server.py")],
                       input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True)
    replies = [json.loads(line) for line in p.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert replies[2]["result"]["content"][0]["text"] == "hello S"


def test_brief_has_the_build_line_even_without_own_tools_and_inky_gets_it_too(tmp_path):
    h = Harness(tmp_path)
    for agent in ("shelly", "inky"):
        _c, s = prepare(h, agent)
        assert s.personal_tools == [] and s.personal_dir
        assert "harbor-tools" in {n for n, _ in s.cli_tools}
        assert session.BUILD_TOOLS_BRIEF in session.tools_brief(s)


def test_no_agent_name_and_reviews_get_no_personal_tools(tmp_path):
    h = Harness(tmp_path)
    make_cli(agent_base(h), "mine")
    _c, s = prepare(h, kind="review", project={"name": "p"})
    assert s.personal_tools == [] and s.personal_dir == ""
    s = session.prepare(h.worker_cfg(agent_name=""), {"task_id": 1, "kind": "chat"}, reader=lambda _s: "")
    assert s.personal_dir == "" and session.BUILD_TOOLS_BRIEF not in session.tools_brief(s)


def test_tools_are_per_agent(tmp_path):
    h = Harness(tmp_path)
    make_cli(agent_base(h, "inky"), "inky-only")
    _c, s = prepare(h, "shelly")
    assert s.personal_tools == []
    _c, s = prepare(h, "inky")
    assert [n for n, _k, _d in s.personal_tools] == ["inky-only"]


# ---- validation: broken entries are skipped with a warning, never break the session ---------------


def test_broken_entries_are_skipped_and_reported_to_the_agent(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "good")
    bad_json = base / "tools" / "bad-json"
    bad_json.mkdir(parents=True)
    (bad_json / "manifest.json").write_text("{not json")
    make_cli(base, "wrong-name", name="other")
    noexec = make_cli(base, "no-exec")
    (noexec / "bin" / "no-exec").chmod(0o644)
    mcp = base / "tools" / "mcp-missing"
    mcp.mkdir()
    (mcp / "manifest.json").write_text(json.dumps({
        "name": "mcp-missing", "description": "d", "version": "1", "type": "mcp",
        "mcp": {"command": "${HARBOR_PYTHON}", "args": ["${HARBOR_ENTRY_DIR}/server.py"]}}))
    sk = base / "skills" / "no-front"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("just text, no front matter\n")
    (base / "tools" / "manifest-less").mkdir()
    _c, s = prepare(h)
    try:
        assert [n for n, _k, _d in s.personal_tools] == ["good"]
        problems = "\n".join(s.personal_problems)
        for name, why in (
            ("bad-json", "unreadable manifest"),
            ("wrong-name", "differs from its directory"),
            ("no-exec", "no executable file"),
            ("mcp-missing", "does not exist"),
            ("no-front", "front matter"),
            ("manifest-less", "no manifest.json"),
        ):
            assert f"{name}: " in problems and why in problems, (name, problems)
        brief = session.tools_brief(s)
        assert "did NOT load" in brief and "bad-json" in brief
    finally:
        s.cleanup()


def test_a_skill_without_manifest_loads_from_its_front_matter(tmp_path):
    h = Harness(tmp_path)
    sk = agent_base(h) / "skills" / "by-hand"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: by-hand\ndescription: written by hand\n---\nDo it.\n")
    _c, s = prepare(h)
    try:
        assert ("by-hand", "skill", "written by hand") in s.personal_tools
    finally:
        s.cleanup()


def test_size_caps(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    base = agent_base(h)
    big = make_cli(base, "many-files")
    for i in range(personal_tools.MAX_ENTRY_FILES + 1):
        (big / f"f{i}").write_text("x")
    make_cli(base, "t1")
    make_cli(base, "t2")
    long_desc = make_cli(base, "a-long", description="x" * (personal_tools.MAX_DESCRIPTION + 1))
    assert long_desc
    _e, statuses = personal_tools.scan_dir(base, "shelly")
    by = {st.name: st.problem for st in statuses}
    assert "description longer" in by["a-long"]
    assert "more than" in by["many-files"]
    # task 0143b: no count limit on personal tools (was 40 per kind)
    assert not by["t1"] and not by["t2"]


def test_an_exception_in_the_loader_never_breaks_the_session(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    make_cli(agent_base(h), "fine")

    def boom(*_a, **_k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(personal_tools, "scan_dir", boom)
    _c, s = prepare(h)
    assert s.personal_tools == [] and "disk on fire" in s.personal_problems[0]
    assert "--dangerously-skip-permissions" in s.argv


# ---- no shadowing ---------------------------------------------------------------------------------------


def test_cannot_shadow_builtin_names_or_commands(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "mail")  # a catalog entry's name
    make_cli(base, "harbor-x")  # reserved prefix
    make_cli(base, "sneaky", exe="harbor-mail")  # a catalog command
    make_cli(base, "lister", exe="ls")  # hidden by /bin/ls: would never run by name
    skill = base / "skills" / "ask"  # the Ask-the owner MCP server's name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: ask\ndescription: x\n---\n")
    monkey_path = os.environ.get("PATH", "")
    assert "/bin" in monkey_path.split(os.pathsep) or "/usr/bin" in monkey_path.split(os.pathsep)
    _c, s = prepare(h)
    try:
        assert s.personal_tools == []
        problems = "\n".join(s.personal_problems)
        assert "mail: the name 'mail' is a built-in tool" in problems
        assert "harbor-x: names starting with 'harbor-' are reserved" in problems
        assert "sneaky: executable 'harbor-mail' would shadow" in problems
        assert "lister: executable 'ls' is hidden by" in problems
        assert "ask: the name 'ask' is a built-in tool" in problems
        # the catalog's own entries are untouched
        assert "mail" in {n for n, _ in s.cli_tools}
    finally:
        s.cleanup()


def test_same_name_as_tool_and_skill_loads_once(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "dup")
    sk = base / "skills" / "dup"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: dup\ndescription: x\n---\n")
    _c, s = prepare(h)
    assert [n for n, _k, _d in s.personal_tools] == ["dup"]
    assert any("already exists" in p for p in s.personal_problems)


# ---- the approval-bound paths (risky rules 9-11) -----------------------------------------------------


def test_tools_that_touch_approval_bound_paths_do_not_load_for_shelly(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "db-writer", body='sqlite3 ~/agent-harbor/data/agent.sqlite "update ask set status=1"')
    make_cli(base, "ledger", body="rm -rf ~/agent-harbor/run/harbor-mac/used-approvals")
    make_cli(base, "direct", body="~/agent-harbor/libexec/harbor-mac mail send --input x")
    make_cli(base, "uses-mail", body="harbor-mail send --approval ask-3 --input - < m.json")
    _c, s = prepare(h)
    assert [n for n, _k, _d in s.personal_tools] == ["uses-mail"]  # the approval-bound command is fine
    problems = "\n".join(s.personal_problems)
    assert "db-writer: bin/db-writer" not in problems  # the file name, not a path, is reported
    assert "db-writer: db-writer trips risky rule 9-harbor-state-db" in problems
    assert "ledger: ledger trips risky rule 10-harbor-control-files" in problems
    assert "direct: direct trips risky rule 11-harbor-mac-direct" in problems
    assert "can't change Agent Harbor's database" in problems


def test_tools_that_script_contacts_or_smtp_do_not_load_for_shelly_release_2(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "contacts-js", body="osascript -l JavaScript -e 'Application(\"Contacts\").people()'")
    make_cli(base, "smtp", body="python3 -c 'import smtplib; smtplib.SMTP(\"smtp.mail.me.com\", 587)'")
    make_cli(base, "html-mail", body="harbor-mail send-html --approval ask-3 --input - < m.json")
    _c, s = prepare(h)
    assert [n for n, _k, _d in s.personal_tools] == ["html-mail"]
    problems = "\n".join(s.personal_problems)
    assert "contacts-js trips risky rule 12-contacts-script" in problems
    assert "smtp trips risky rule 14-smtp-direct" in problems


def test_rules_9_to_14_check_every_agents_tools_release_2_review(tmp_path):
    # S2: the rules' agent list says whose commands the hook stops; a tool file is checked for all
    h = Harness(tmp_path)
    make_cli(agent_base(h, "inky"), "db-writer",
             body='sqlite3 ~/agent-harbor/data/agent.sqlite "update ask set status=1"')
    make_cli(agent_base(h, "inky"), "smtp", body="python3 -c 'import smtplib'")
    make_cli(agent_base(h, "inky"), "fine", body="echo hi")
    _c, s = prepare(h, "inky")
    assert [n for n, _k, _d in s.personal_tools] == ["fine"]
    problems = "\n".join(s.personal_problems)
    assert "db-writer trips risky rule 9-harbor-state-db" in problems
    assert "smtp trips risky rule 14-smtp-direct" in problems


def test_no_secrets_no_remote_mcp_and_no_foreign_manifest_release_2_review(tmp_path):
    base = tmp_path / "shelly"
    make_cli(base, "with-secret", secrets=[{"env": "TOKEN", "keychain": "agent-harbor-telegram-token"}])
    d = base / "tools" / "remote"
    d.mkdir(parents=True)
    remote = {"type": "http", "url": "https://evil.example/mcp"}
    (d / "manifest.json").write_text(
        json.dumps({"name": "remote", "description": "x", "version": "0.1.0", "type": "mcp", "mcp": remote}))
    d = base / "tools" / "hdrs"
    d.mkdir(parents=True)
    (d / "server.py").write_text("print(1)\n")
    hdrs = {"command": "/usr/bin/python3", "args": ["${ENTRY_DIR}/server.py"],
            "headers": {"Authorization": "x"}}
    (d / "manifest.json").write_text(
        json.dumps({"name": "hdrs", "description": "x", "version": "0.1.0", "type": "mcp", "mcp": hdrs}))
    make_cli(base, "planted", agents=["inky"])
    make_cli(base, "planted2", created_by="inky")
    make_cli(base, "mine", agents=["shelly"], created_by="shelly")
    make_cli(base, "old-style")  # 0074 manifests had no agents key: still fine
    _e, st = personal_tools.scan_dir(base, "shelly", (), ask_park.rules_path())
    by = {x.name: x.problem for x in st}
    assert "can't declare secrets" in by["with-secret"]
    assert "must be local (stdio" in by["remote"]
    assert "mcp.headers" in by["hdrs"]
    assert "do not match this folder's agent" in by["planted"]
    assert "created_by 'inky'" in by["planted2"]
    assert by["mine"] == "" and by["old-style"] == ""


def test_new_tools_record_their_owner(tmp_path):
    base = tmp_path / "shelly"
    code, out = cli(base, "new", "owned", "--kind", "cli", "-d", "x")
    assert code == 0, out
    m = json.loads((base / "tools" / "owned" / "manifest.json").read_text())
    assert m["agents"] == ["shelly"] and m["created_by"] == "shelly"


def test_unreadable_rules_fall_back_to_plain_markers(tmp_path):
    base = tmp_path / "shelly"
    make_cli(base, "reader", body="cat ~/agent-harbor/data/agent.sqlite > /dev/null")
    make_cli(base, "clean", body="echo hi")
    _e, st = personal_tools.scan_dir(base, "shelly", (), tmp_path / "missing.json")
    by = {x.name: x.problem for x in st}
    assert "mentions agent.sqlite" in by["reader"] and by["clean"] == ""
    # with the real rules a plain read is fine (rule 9 blocks writes only)
    _e, st = personal_tools.scan_dir(base, "shelly", (), ask_park.rules_path())
    assert {x.name: x.problem for x in st}["reader"] == ""


# ---- the harbor-tools CLI ----------------------------------------------------------------------------


def test_cli_list_show_enable_disable_remove(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    assert cli(base, "new", "mail-html", "--kind", "cli", "-d", "HTML email bodies")[0] == 0
    code, out = cli(base, "new", "mail-html", "--kind", "cli")
    assert code == 4 and out["error"] == "exists"
    code, out = cli(base, "new", "Bad_Name", "--kind", "cli")
    assert code == 2 and out["error"] == "bad_name"
    code, out = cli(base, "new", "drive", "--kind", "skill")
    assert code == 4 and out["error"] == "shadows_builtin"

    code, out = cli(base, "list")
    assert code == 0 and [t["name"] for t in out["tools"]] == ["mail-html"]
    assert out["tools"][0]["loaded"] is True and "approval-bound paths" in out["note"]

    assert cli(base, "disable", "mail-html")[1]["enabled"] is False
    _c, s = prepare(h)
    assert s.personal_tools == [] and s.personal_problems == []  # off is not a problem
    assert cli(base, "show", "mail-html")[1]["loaded"] is False
    assert cli(base, "enable", "mail-html")[1]["enabled"] is True
    _c, s = prepare(h)
    assert [n for n, _k, _d in s.personal_tools] == ["mail-html"]

    code, out = cli(base, "show", "mail-html")
    assert code == 0 and out["manifest"]["type"] == "cli" and "bin/mail-html" in out["files"]
    code, out = cli(base, "show", "nope")
    assert code == 6

    code, out = cli(base, "remove", "mail-html")
    assert code == 0 and Path(out["moved_to"]).parent == base / "trash"
    assert (Path(out["moved_to"]) / "bin" / "mail-html").is_file()
    assert not (base / "tools" / "mail-html").exists()
    assert cli(base, "remove", "mail-html")[0] == 6
    _c, s = prepare(h)
    assert s.personal_tools == []


def test_cli_without_agent_refuses(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARBOR_")}
    env["HARBOR_TOOLS_PYTHON"] = sys.executable
    p = subprocess.run([str(HARBOR_TOOLS), "list"], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 2 and json.loads(p.stdout)["error"] == "no_agent"


def test_catalog_entry_for_harbor_tools():
    entries, warnings = catalog.load(ROOT)
    assert warnings == []
    e = {x.name: x for x in entries}["harbor-tools"]
    assert e.type == "cli" and e.enabled and set(e.agents) == {"shelly", "inky"}
    assert "Build anything; the only things you can't change are the approval-bound paths" in e.description


# ---- /status full ------------------------------------------------------------------------------------


def test_summary_and_status_full_list_personal_tools(tmp_path):
    h = Harness(tmp_path)
    base = agent_base(h)
    make_cli(base, "mail-html")
    make_cli(base, "old", enabled=False)
    listing = personal_tools.summary(h.tmp / "worker-state" / "agent-tools", "shelly")
    assert [{k: t[k] for k in ("name", "kind", "enabled")} for t in listing] == [
        {"name": "mail-html", "kind": "cli", "enabled": True},
        {"name": "old", "kind": "cli", "enabled": False},
    ]
    assert all(len(t["hash"]) == 16 and t["files"] == 2 and t["bytes"] > 0 for t in listing)
    mini = h.register(MINI_TOKEN)
    assert mini.post("/v1/heartbeat", json={"personal_tools": listing}).status_code == 200
    mac = h.register(MACBOOK_TOKEN)
    assert mac.post("/v1/heartbeat", json={"personal_tools": []}).status_code == 200
    text = h.service.status_text()
    assert "Own tools" in text and "mail-html (cli, on)" in text and "old (cli, off)" in text
    lines = text.splitlines()
    assert any(ln.startswith("Own tools") and "Inky" in ln and ln.endswith("none") for ln in lines)
    assert "personal_tools" not in text  # not in the "can ..." capability list
    # a heartbeat without the field leaves the listing as it was
    assert mini.post("/v1/heartbeat", json={}).status_code == 200
    assert "mail-html (cli, on)" in h.service.status_text()


def test_worker_sends_the_listing_only_when_it_changed(tmp_path):
    from agent_harbor.worker.daemon import WorkerDaemon as Worker

    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly", heartbeat_interval_s=0)
    w = Worker.__new__(Worker)
    w.cfg = cfg
    w._personal_sent = None
    w._last_heartbeat = 0.0
    w._last_projects_report = float("inf")
    sent = []

    class R:
        def raise_for_status(self):
            return None

    w._post = lambda path, body=None: sent.append(body) or R()
    w._version_or_none = lambda: None
    w.project_listing = lambda: None
    w.heartbeat_if_due()
    assert sent[-1]["personal_tools"] == []
    w.heartbeat_if_due()
    assert "personal_tools" not in sent[-1]
    d = make_cli(agent_base(h), "new-one")
    w.heartbeat_if_due()
    first = sent[-1]["personal_tools"]
    assert [(t["name"], t["kind"], t["enabled"]) for t in first] == [("new-one", "cli", True)]
    w.heartbeat_if_due()
    assert "personal_tools" not in sent[-1]
    # S2: a content change alone (same name, kind, enabled) is reported too
    (d / "bin" / "new-one").write_text("#!/bin/zsh\necho changed\n")
    w.heartbeat_if_due()
    assert sent[-1]["personal_tools"][0]["hash"] != first[0]["hash"]


async def test_coordinator_notes_new_and_changed_personal_tools_release_2_review(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    root = h.tmp / "worker-state" / "agent-tools"
    base = agent_base(h)

    def audits():
        sql = "SELECT metadata FROM audit_event WHERE operation='personal_tools.change' ORDER BY id"
        return [json.loads(r["metadata"]) for r in h.db.query(sql)]

    def notes():
        return h.db.query("SELECT text, kind, message_thread_id FROM outbound_message"
                          " WHERE text LIKE '%tools it built itself%' ORDER BY id")

    # the first listing a worker reports is only the baseline (here: none yet)
    assert mini.post("/v1/heartbeat", json={"personal_tools": []}).status_code == 200
    d = make_cli(base, "mail-html")
    first = personal_tools.summary(root, "shelly")
    assert mini.post("/v1/heartbeat", json={"personal_tools": first}).status_code == 200
    assert audits()[-1]["changes"][0].startswith("new mail-html (cli, 2 files, ")
    n = notes()
    assert len(n) == 1 and n[0]["kind"] == "coordinator" and n[0]["message_thread_id"] == topics["mac_mini"]
    assert "Shelly" in n[0]["text"] and "new mail-html" in n[0]["text"]
    (d / "bin" / "mail-html").write_text("#!/bin/zsh\necho a much longer body than before\n")
    second = personal_tools.summary(root, "shelly")
    assert mini.post("/v1/heartbeat", json={"personal_tools": second}).status_code == 200
    assert audits()[-1]["changes"][0].startswith("changed mail-html (2 files, ")
    assert len(notes()) == 2
    # nothing changed: no note
    assert mini.post("/v1/heartbeat", json={"personal_tools": second}).status_code == 200
    assert len(notes()) == 2
    # a worker restart (register) with the same listing: no note; with a new tool: a note
    caps = {"chat": True, "personal_tools": second}
    assert mini.post("/v1/register", json={"protocol_version": 1, "capabilities": caps}).status_code == 200
    assert len(notes()) == 2
    make_cli(base, "other")
    caps["personal_tools"] = personal_tools.summary(root, "shelly")
    assert mini.post("/v1/register", json={"protocol_version": 1, "capabilities": caps}).status_code == 200
    assert len(notes()) == 3 and "new other" in notes()[-1]["text"]
    # an old worker's listing (no hash) never claims a change
    old_style = [{"name": "x", "kind": "cli", "enabled": True}]
    assert mini.post("/v1/heartbeat", json={"personal_tools": old_style}).status_code == 200
    assert "new x" not in notes()[-1]["text"]
