"""Night 2026-10-26 WP2: the tools/skills catalog (enablement per agent + scope, MCP config, skills
staging, secrets never on disk), the audit hook (jsonl, redaction, rotation, fail open) and what
every claude process gets (--dangerously-skip-permissions, the hook, DISABLE_AUTOUPDATER=1)."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest
from phase1_helpers import Harness

from agent_harbor.worker import audit_hook, catalog, runner_claude, session

ROOT = Path(__file__).resolve().parent.parent
SECRET = "s3cr3t-VALUE-never-on-disk-7f3a"


def write_entry(root: Path, sub: str, name: str, **manifest) -> Path:
    d = root / sub / name
    d.mkdir(parents=True)
    m = {"name": name, "description": f"{name} test", "version": "1.0.0", **manifest}
    (d / "manifest.json").write_text(json.dumps(m))
    if manifest.get("type") == "skill":
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\nSay hi.\n")
    return d


@pytest.fixture
def cat(tmp_path):
    root = tmp_path / "catalog"
    write_entry(root, "skills", "hello", type="skill", enabled=True, agents=["shelly", "inky"])
    write_entry(
        root, "skills", "family-lists", type="skill", enabled=True, agents=["family:*"], scopes=["family:*"]
    )
    write_entry(root, "skills", "off", type="skill", enabled=False, agents=["*"])
    write_entry(
        root,
        "tools",
        "notes-mcp",
        type="mcp",
        enabled=True,
        agents=["shelly"],
        scopes=["personal", "project:*"],
        secrets=[{"env": "NOTES_API_KEY", "keychain": "agent-harbor-notes"}],
        mcp={"command": "${HARBOR_ENTRY_DIR}/server.py", "args": ["--root", "${HARBOR_ENTRY_DIR}"],
             "env": {"NOTES_MODE": "ro"}},
    )
    write_entry(root, "tools", "web-mcp", type="mcp", enabled=True, agents=["inky"],
                mcp={"type": "http", "url": "https://example.invalid/mcp"})
    cli = write_entry(
        root, "tools", "fam-cli", type="cli", enabled=True, agents=["shelly"], cli={"path": "bin"}
    )
    (cli / "bin").mkdir()
    return root


# ---- catalog ------------------------------------------------------------------------------------


def test_repo_catalog_loads_and_example_skill_is_off_by_default():
    entries, warnings = catalog.load(ROOT)
    assert warnings == []
    names = {e.name: e for e in entries}
    hello = names["harbor-hello"]
    assert hello.type == "skill" and hello.enabled is False and "family:*" in hello.agents
    assert not any(n.startswith("_") for n in names)  # templates are skipped
    # task 0033: Ask-the owner; task 0048: the engine tool (Shelly, personal scope); W10: the files
    # catalog (Shelly only, dropped at staging while its Keychain token is missing); task 0063: the
    # whole-Drive tool
    shelly = {e.name for e in catalog.enabled_for(entries, ["shelly"], "personal")}
    # 0063: drive; 0065: mail/cal/reminders on; 0066: contacts (read-only); 0067: contacts-write;
    # 0074: harbor-tools (both agents build their own tools); 0121: weather (both agents); 0109: messages
    assert shelly == {
        "ask", "engine", "files", "drive", "mail", "cal", "reminders", "contacts", "contacts-write",
        "harbor-tools", "weather", "messages", "handoff",  # 0142: hand-over between agents
    }
    inky = {e.name for e in catalog.enabled_for(entries, ["inky"], "personal")}
    assert inky == {"ask", "harbor-tools", "weather", "handoff"}


def test_enablement_per_agent_and_scope(cat):
    entries, warnings = catalog.load(cat)
    assert warnings == []

    def names(agent_names, scope):
        return sorted(e.name for e in catalog.enabled_for(entries, agent_names, scope))

    assert names(["shelly", "mini-worker"], "personal") == ["fam-cli", "hello", "notes-mcp"]
    assert names(["shelly"], "project:agent-harbor") == ["fam-cli", "hello", "notes-mcp"]
    assert names(["shelly"], "family:household") == ["fam-cli", "hello"]  # notes-mcp: scope
    assert names(["inky"], "personal") == ["hello", "web-mcp"]
    # a future family agent: data only, no code change
    assert names(["family:andy"], "family:household") == ["family-lists"]
    assert names(["family:andy"], "personal") == []
    assert names(["stranger"], "personal") == []  # nobody gets an entry by default


@pytest.mark.parametrize(
    "manifest, why",
    [
        ({"name": "other", "type": "skill"}, "differs from its directory"),
        ({"type": "plugin"}, "type"),
        ({"type": "mcp", "mcp": {"args": []}}, "mcp.command"),
        ({"type": "mcp", "mcp": {"command": "x", "env": {"PATH": "/evil"}}}, "reserved"),
        ({"type": "cli", "secrets": [{"env": "DISABLE_AUTOUPDATER", "keychain": "k"}]}, "secret env"),
        ({"type": "cli", "secrets": [{"env": "OK", "keychain": "bad name;rm"}]}, "keychain"),
        ({"type": "cli", "cli": {"path": "../../bin"}}, "inside"),
        ({"type": "skill", "nosk": 1}, "SKILL.md"),
    ],
)
def test_invalid_manifests_are_skipped_with_a_warning(tmp_path, manifest, why):
    d = tmp_path / ("tools" if manifest["type"] in ("mcp", "cli", "plugin") else "skills") / "bad"
    d.mkdir(parents=True)
    m = {"name": "bad", "description": "x", "version": "1", "enabled": True, "agents": ["*"], **manifest}
    m.pop("nosk", None)
    (d / "manifest.json").write_text(json.dumps(m))
    write_entry(tmp_path, "skills", "good", type="skill", enabled=True, agents=["*"])
    entries, warnings = catalog.load(tmp_path)
    assert [e.name for e in entries] == ["good"]
    assert len(warnings) == 1 and why in warnings[0], warnings


def test_mcp_config_references_secrets_by_env_name_only(cat):
    entries, _ = catalog.load(cat)
    usable, env, warnings = catalog.resolve_secrets(
        catalog.enabled_for(entries, ["shelly", "inky"], "personal"), lambda service: SECRET
    )
    assert env == {"NOTES_API_KEY": SECRET} and warnings == []
    cfg = catalog.mcp_config(usable)
    entry_dir = str((cat / "tools" / "notes-mcp").resolve())
    assert cfg["mcpServers"]["notes-mcp"] == {
        "type": "stdio",
        "command": f"{entry_dir}/server.py",
        "args": ["--root", entry_dir],
        "env": {"NOTES_MODE": "ro", "NOTES_API_KEY": "${NOTES_API_KEY}"},
    }
    assert cfg["mcpServers"]["web-mcp"] == {"type": "http", "url": "https://example.invalid/mcp"}
    assert SECRET not in json.dumps(cfg)


def test_missing_secret_drops_only_that_tool_and_never_names_a_value(cat):
    entries, _ = catalog.load(cat)

    def reader(service):
        raise RuntimeError("not found")

    enabled = catalog.enabled_for(entries, ["shelly"], "personal")
    usable, env, warnings = catalog.resolve_secrets(enabled, reader)
    assert sorted(e.name for e in usable) == ["fam-cli", "hello"] and env == {}
    assert warnings == ["notes-mcp: Keychain item 'agent-harbor-notes' not available; mcp not loaded"]


# ---- session: what every claude process gets ------------------------------------------------------


def test_session_flags_env_and_skills_without_secrets_on_disk(tmp_path, cat):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly", catalog_dir=cat)
    task = {"task_id": 7, "kind": "chat", "agent_id": "mini-worker"}
    s = session.prepare(cfg, task, reader=lambda service: SECRET)
    a = s.argv
    assert a[0] == "--dangerously-skip-permissions" and "--strict-mcp-config" in a
    settings = json.loads(a[a.index("--settings") + 1])
    assert settings["disableAllHooks"] is False
    group, risky = settings["hooks"]["PreToolUse"]  # task 0033: + the risky-actions hook
    assert "risky_hook.py" in risky["hooks"][0]["command"]
    assert group["matcher"] == "*" and group["hooks"][0]["timeout"] == 10
    hook_cmd = group["hooks"][0]["command"]
    for part in ("audit_hook.py", "--agent shelly", "--scope personal", "--task 7", "--kind chat"):
        assert part in hook_cmd
    mcp = json.loads(a[a.index("--mcp-config") + 1])
    assert sorted(mcp["mcpServers"]) == ["notes-mcp"] == s.mcp_servers
    # skills: copied into <session dir>/.claude/skills/<name>/ and the dir passed with --add-dir
    assert a[a.index("--add-dir") + 1] == str(s.session_dir) and s.skills == ["hello"]
    staged = s.session_dir / ".claude" / "skills" / "hello"
    assert (staged / "SKILL.md").is_file() and not (staged / "manifest.json").exists()
    # env: no auto-update, the secret, the CLI tool's bin first on PATH
    assert s.env["DISABLE_AUTOUPDATER"] == "1" and s.env["NOTES_API_KEY"] == SECRET
    full = session.apply_env({"PATH": "/usr/bin:/bin"}, s)
    assert full["PATH"] == str((cat / "tools" / "fam-cli" / "bin").resolve()) + ":/usr/bin:/bin"
    # the secret is nowhere on disk or on the command line
    assert SECRET not in " ".join(a)
    for p in s.session_dir.rglob("*"):
        if p.is_file():
            assert SECRET not in p.read_text(errors="replace")
    s.cleanup()
    assert not s.session_dir.exists()


def test_scope_and_names_are_data():
    assert session.scope_of({"scope": "family:household"}) == "family:household"
    assert session.scope_of({"project": {"name": "agent-harbor"}}) == "project:agent-harbor"
    assert session.scope_of({}) == "personal"


def test_no_catalog_entries_still_gets_permissions_hook_and_no_autoupdate(tmp_path):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(catalog_dir=tmp_path / "empty")
    s = session.prepare(cfg, {"task_id": 1}, reader=lambda service: pytest.fail("no secret needed"))
    assert s.argv[0] == "--dangerously-skip-permissions" and "--mcp-config" not in s.argv
    assert "--add-dir" not in s.argv and s.session_dir is None
    assert s.env == {"DISABLE_AUTOUPDATER": "1"}


def test_every_claude_process_gets_the_flag_env_and_audit(tmp_path, monkeypatch):
    """runner_claude._invoke (the single launch path for chat, plan, local, dev and review) runs the
    fake claude with --dangerously-skip-permissions and DISABLE_AUTOUPDATER=1, and the hook from
    --settings writes the audit record."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_RUN_HOOK", "curl -H 'Authorization: Bearer abcdefgh12345' x")
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "0")  # whatever the worker's env says
    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly", catalog_dir=tmp_path / "empty")
    task = {"task_id": 42, "kind": "dev", "project": {"name": "proj"}}
    cmd = [cfg.claude_bin, "-p", "hello", "--output-format", "json"]
    code, out, err = runner_claude._invoke(cfg, cmd, tmp_path, lambda: True, task=task)
    assert code == 0, err
    (call,) = [json.loads(x) for x in log.read_text().splitlines()]
    assert "--dangerously-skip-permissions" in call["argv"]
    assert call["env"]["DISABLE_AUTOUPDATER"] == "1"
    (rec,) = [json.loads(x) for x in cfg.audit_log_path.read_text().splitlines()]
    assert rec["agent"] == "shelly" and rec["task"] == 42 and rec["kind"] == "dev"
    assert rec["scope"] == "project:proj" and rec["tool"] == "Bash" and rec["session"] == "fake-session"
    assert rec["input"]["command"] == "curl -H 'Authorization: Bearer [REDACTED]' x"
    assert oct(cfg.audit_log_path.stat().st_mode & 0o777) == "0o600"


def test_child_env_disables_autoupdate_and_drops_tokens(monkeypatch):
    monkeypatch.setenv("HARBOR_WORKER_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_TOKEN", "x")
    env = runner_claude._child_env()
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert "HARBOR_WORKER_TOKEN" not in env and "TELEGRAM_TOKEN" not in env


# ---- audit hook ---------------------------------------------------------------------------------


def run_hook(log: Path, event, *extra) -> tuple[int, str]:
    err = io.StringIO()
    stdin = io.StringIO(event if isinstance(event, str) else json.dumps(event))
    import contextlib

    with contextlib.redirect_stderr(err):
        rc = audit_hook.main(["--log", str(log), "--agent", "inky", "--task", "3", *extra], stdin=stdin)
    return rc, err.getvalue()


def bash(cmd: str) -> dict:
    return {"session_id": "s1", "cwd": "/w", "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": cmd, "description": "d"}}


@pytest.mark.parametrize(
    "cmd, leaked",
    [
        ("export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 && gh pr list", "ghp_abc"),
        ("OPENAI_API_KEY='sk-live-123456' python x.py", "sk-live"),
        ("mysql --password=hunter2hunter2 db", "hunter2"),
        ("curl https://bob:pa55word@example.com/", "pa55word"),
        ("echo sk-" + "ant-api03-" + "A" * 24, "AAAAAAAAAAAA"),  # split: the repo secret scan
        ("curl https://api.telegram.org/bot1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawz/getMe", "AAHdq"),
        ("PUSHOVER_USER_KEY=uQiRzpo4DXghDmr9QzzfQu27cmVRsG pushover", "uQiRzpo"),
        # review fix 7
        ("mysql -u root -pS3cretPw0rd db", "S3cretPw0rd"),
        ("mysqldump -h db -p'my pw x' app > d.sql", "my pw x"),
        ("sshpass -p hunter2hunter2 ssh pi@host", "hunter2"),
        ("sshpass -phunter2hunter2 ssh pi@host", "hunter2"),
        ("curl -H 'X-Api-Key: k3yk3yk3y' https://api.example.com", "k3yk3yk3y"),
        ("curl -H 'Authorization: Basic Zm9vOmJhcg==' https://x", "Zm9vOmJhcg"),
        ("curl -H 'Cookie: sid=c00kiev4lue' https://x", "c00kiev4lue"),
        ("curl -d '{\"token\": \"t0kent0ken\", \"user\": \"bob\"}' https://x", "t0kent0ken"),
        ("curl -d '{\"password\":\"pw-in-json\"}' https://x", "pw-in-json"),
        ('echo "{\\"api_key\\": \\"escaped-k3y\\"}"', "escaped-k3y"),
        # night 1 review fix 1 (risky-match excerpts)
        ("security add-generic-password -U -a me -s svc -w hunter2pw", "hunter2pw"),
        ("security add-internet-password -a me -s host -w 'pw with space'", "pw with space"),
        ("curl -u alice:hunter2pw https://x", "hunter2pw"),
        ("curl --user alice:hunter2pw https://x", "hunter2pw"),
        ("dscl . -passwd /Users/bob oldpw111 newpw222", "pw111"),
        ("dscl . -passwd /Users/bob oldpw111 newpw222", "pw222"),
        ("tool --password=hunter2pw", "hunter2pw"),
        ("tool --password hunter2pw", "hunter2pw"),
        ("wget --http-password=hunter2pw https://x", "hunter2pw"),
        ("sysadminctl -addUser bob -password hunter2pw", "hunter2pw"),
        ("sysadminctl -adminPassword hunter2pw -x", "hunter2pw"),
        ("somecli -p hunter2pw", "hunter2pw"),
        ("cd x && zip -P hunter2pw a.zip f", "hunter2pw"),
    ],
)
def test_hook_redacts_secrets(tmp_path, cmd, leaked):
    log = tmp_path / "a.jsonl"
    assert run_hook(log, bash(cmd)) == (0, "")
    text = log.read_text()
    assert leaked not in text and "[REDACTED]" in text


def test_hook_writes_one_json_line_per_call_without_file_contents(tmp_path):
    log = tmp_path / "logs" / "a.jsonl"
    write = {"session_id": "s2", "cwd": "/w", "tool_name": "Write",
             "tool_input": {"file_path": "/w/x.env", "content": "API_TOKEN=supersecret\n" * 50}}
    assert run_hook(log, bash("ls -la"))[0] == 0
    assert run_hook(log, write, "--kind", "dev", "--scope", "project:p")[0] == 0
    a, b = [json.loads(x) for x in log.read_text().splitlines()]
    assert a["tool"] == "Bash" and a["input"]["command"] == "ls -la" and a["task"] == 3
    assert a["agent"] == "inky" and a["session"] == "s1" and a["cwd"] == "/w" and a["ts"].endswith("Z")
    assert b["tool"] == "Write" and b["input"] == {"file_path": "/w/x.env", "content_chars": 1100}
    assert b["kind"] == "dev" and b["scope"] == "project:p" and "supersecret" not in log.read_text()


def test_hook_truncates_long_commands(tmp_path):
    log = tmp_path / "a.jsonl"
    run_hook(log, bash("echo " + "x" * 10_000))
    rec = json.loads(log.read_text())
    assert len(rec["input"]["command"]) < audit_hook.MAX_FIELD + 50


def test_hook_rotates_at_the_cap(tmp_path):
    log = tmp_path / "a.jsonl"
    for _ in range(40):
        run_hook(log, bash("echo " + "y" * 200), "--max-bytes", "2048", "--keep", "2")
    assert log.stat().st_size < 2048 + 1024
    assert (tmp_path / "a.jsonl.1").exists() and (tmp_path / "a.jsonl.2").exists()
    assert not (tmp_path / "a.jsonl.3").exists()


def test_hook_fails_open(tmp_path):
    blocked = tmp_path / "dir-not-file"
    blocked.mkdir()
    rc, err = run_hook(blocked, bash("ls"))  # the log path is a directory: cannot write
    assert rc == 0 and "agent-harbor audit hook: not logged" in err
    rc, err = run_hook(tmp_path / "ok.jsonl", "{not json")  # garbage on stdin: logged as unparsed
    assert rc == 0 and json.loads((tmp_path / "ok.jsonl").read_text())["tool"] == "?"
    # bad arguments: argparse would exit 2, which would BLOCK the tool call in Claude Code
    assert audit_hook.main(["--nope"], stdin=io.StringIO("{}")) == 0


def test_hook_script_runs_standalone_and_exits_zero(tmp_path):
    """As Claude Code runs it: a shell command, event JSON on stdin, nothing on stdout."""
    log = tmp_path / "a.jsonl"
    cfg = Harness(tmp_path).worker_cfg(audit_log_path=log)
    cmd = session.hook_settings(cfg, "shelly", "personal", 5, "chat")["hooks"]["PreToolUse"][0]["hooks"][0]
    r = subprocess.run(cmd["command"], shell=True, input=json.dumps(bash("uptime")), text=True,
                       capture_output=True, timeout=30, env={**os.environ, "PYTHONPATH": ""})
    assert r.returncode == 0 and r.stdout == "", r.stderr
    assert json.loads(log.read_text())["input"]["command"] == "uptime"


@pytest.mark.parametrize("cmd", ["mysql -p db", "ssh -p2222 host", "git log -p", "mysql -P3306 -h x",
                                 "mkdir -p /tmp/x", "ssh -p 2222 host", "git commit -p f",
                                 "uv run pytest -p no:cacheprovider",
                                 "security find-generic-password -s x -w",
                                 "git commit -m 'author: Bob'", "curl -H 'Content-Type: application/json' u"])
def test_hook_redaction_leaves_harmless_commands_alone(tmp_path, cmd):
    log = tmp_path / "a.jsonl"
    assert run_hook(log, bash(cmd)) == (0, "")
    assert json.loads(log.read_text())["input"]["command"] == cmd


def test_hook_redacts_values_under_secret_keys(tmp_path):
    log = tmp_path / "a.jsonl"
    ev = {"session_id": "s", "cwd": "/w", "tool_name": "mcp__x__login",
          "tool_input": {"username": "bob", "password": "plainpw123", "api_key": "k-123456"}}
    assert run_hook(log, ev)[0] == 0
    rec = json.loads(log.read_text())
    assert rec["input"]["username"] == "bob" and rec["input"]["password"] == "[REDACTED]"
    assert "plainpw123" not in log.read_text() and "k-123456" not in log.read_text()
