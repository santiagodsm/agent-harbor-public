"""Personal tools and skills: each agent builds its own, with no review and no reinstall (task 0074,
the design notes, the design notes).

Shelly may create the tools she needs. The
shared catalog (worker/catalog.py) changes only through a reviewed merge and a reinstall; this is the
agent's own area next to it, on the worker's internal disk:

    <root>/<agent>/tools/<name>/manifest.json    type "cli" (+ bin/) or "mcp" (+ its server files)
    <root>/<agent>/skills/<name>/SKILL.md        (+ manifest.json, optional for a skill)
    <root>/<agent>/trash/                        what `harbor-tools remove` moved away

<root> is HARBOR_PERSONAL_TOOLS_DIR, else ~/agent-harbor/agent-tools on the mini (where the app dir
exists) and ~/agent-system/agent-tools on the MacBook. The manifest is the catalog's format; for a
personal entry `agents` is always the owner, `enabled` defaults to true and `scopes` to ["*"].

Every session (except reviews) loads the owner's enabled entries, validated each time:
- the catalog's manifest checks, name equal to the directory, unique across tools and skills;
- no shadowing: the name may not be a catalog entry's name or start with "harbor-" (reserved for
  built-ins), and a CLI tool may not ship an executable with such a name; personal CLI directories
  go at the END of PATH, so they can never hide a system or catalog command;
- size caps (files, bytes, manifest, SKILL.md, description, entries per kind);
- the approval-bound paths: the text of every file is checked against the Bash patterns of the
  risky-actions rules 9-14 (Agent Harbor's database, the helper's ledger and control files, the
  helper called directly, Contacts scripted or its database written, direct SMTP), exactly as the
  hook would check a command. Release 2 review (S2): for EVERY agent's tools, not only the agents
  the rules name for commands (a tool file is reused, shared and run later; Inky's included). A tool
  that would trip them is not loaded. Like the hook this is a tripwire, not a boundary (no sandbox,
  accepted): the real guards for mail and contacts are the helper's approval checks, which a tool
  cannot skip because it only calls the same commands;
- release 2 review (S1, S2): no `secrets` (a personal tool never gets a Keychain secret injected),
  MCP servers local only (stdio; no http/sse URL, no `mcp.headers`), and a manifest whose `agents`
  or `created_by` names another agent is refused (the folder's agent owns it; on one machine all
  agents run as the same user, so file ownership cannot tell them apart).
The heartbeat listing (`summary`) carries a content hash, file count and size per entry; the
coordinator posts a low-priority note to the owner when one is new or changed (S2).
A broken entry is skipped with a warning that the agent sees in its brief; it never breaks the
session. The risky-actions hook still inspects every command and MCP call a session makes.

`python -m agent_harbor.worker.personal_tools` is the `harbor-tools` CLI (tools/harbor-tools).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.worker import catalog

KINDS = ("cli", "mcp", "skill")
AGENT_RE = re.compile(r"[a-z0-9][a-z0-9:_-]{0,63}")
RESERVED_PREFIX = "harbor-"  # built-ins only (harbor-mail, harbor-tools, ...)
RESERVED_NAMES = {"harbor-tools", "trash", "agent-harbor"}
# task 0143b: no count limit on the personal tools and skills an agent builds (was 40 each)
MAX_ENTRY_BYTES = 10 * 1024 * 1024  # every session reads them (the paths check)
MAX_ENTRY_FILES = 400
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SKILL_BYTES = 256 * 1024
MAX_DESCRIPTION = 1000
SCAN_MAX_FILE = 2 * 1024 * 1024  # larger files get the plain marker check only (regexes stay fast)
SUMMARY_MAX = 80
# The rules whose Bash patterns a personal tool's files must not trip (config/risky-actions.json).
# Release 2: also 12-13 (Contacts scripted or its database written, task 0071) and 14 (direct SMTP or
# the mail credential, task 0073), which landed after 0074: a tool file is exactly the "script in a
# file" those rules' honest limit names.
PROTECTED_RULE_IDS = (
    "9-harbor-state-db",
    "10-harbor-control-files",
    "11-harbor-mac-direct",
    "12-contacts-script",
    "13-addressbook-store-write",
    "14-smtp-direct",
)
# Used when the rules file cannot be read (fail closed: any mention refuses the tool), and for
# files over SCAN_MAX_FILE.
FALLBACK_MARKERS = (
    "agent.sqlite",
    "agent-harbor/data",
    "libexec/harbor-mac",
    "harbor-mac-targets.json",
    "mail-allowlist.json",
    "engine-connectors.json",
    "used-approvals",
    "config/risky-actions",
    "run/harbor-mac",
    "run/setup",
    "addressbook",
    "cncontactstore",
    "smtplib",
    "example-1password-service-account",
    "agent-harbor-icloud-smtp",
)
LIMIT_NOTE = (
    "Build anything; the only things you can't change are the approval-bound paths (sending mail, "
    "contacts edits) and their records."
)


def default_root() -> Path:
    from agent_harbor import tool_paths

    return tool_paths.personal_root()


def agent_dir(root: Path, agent: str) -> Path:
    """`family:andy` -> <root>/family-andy (agent_harbor/tool_paths, one definition)."""
    from agent_harbor import tool_paths

    return tool_paths.agent_dir(root, agent)


@dataclass(frozen=True)
class Status:
    """One personal entry as `harbor-tools list` and the session see it."""

    name: str
    kind: str  # cli | mcp | skill | ? (unreadable manifest)
    enabled: bool
    path: Path
    problem: str = ""  # empty = valid (loaded when enabled)
    description: str = ""

    @property
    def loaded(self) -> bool:
        return self.enabled and not self.problem

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "enabled": self.enabled,
            "loaded": self.loaded,
            "problem": self.problem or None,
            "description": self.description,
            "path": str(self.path),
        }


# ---- the approval-bound paths check ------------------------------------------------------------


def _protected_rules(rules_path: Path | None, agent: str):
    """(rules, ok). The block rules 9-14, compiled by the hook's own loader, for every agent (release
    2 review S2: the agent list of a rule says whose COMMANDS it stops; a tool file is checked for
    all). ok False = the rules file could not be read or has none of them: use the plain markers."""
    from agent_harbor.worker import risky_hook

    if rules_path is None:
        return [], False
    try:
        rules, _w = risky_hook.load_rules(str(rules_path))
    except (OSError, ValueError):
        return [], False
    keep = [r for r in rules if r["id"] in PROTECTED_RULE_IDS and r["mode"] == "block"]
    return keep, bool(keep)


_PROTECTED_WHY = (
    "personal tools can't change Agent Harbor's database, the helper's approval records or control "
    "files, or run the harbor-mac helper directly (use harbor-mail, harbor-cal, harbor-reminders), "
    "script Contacts or write its database (use harbor-contacts, harbor-contacts-edit), or send mail "
    "over SMTP themselves (use harbor-mail send-html)"
)


def _scan(files: list[Path], rules, rules_ok: bool) -> str:
    """'' or the reason a file trips the approval-bound paths check."""
    from agent_harbor.worker import risky_hook

    for f in files:
        try:
            data = f.read_bytes()
        except OSError as e:
            return f"{f.name}: unreadable ({e.strerror})"
        text = data.decode("utf-8", "replace")
        if not rules_ok or len(data) > SCAN_MAX_FILE:
            low = text.lower()
            hit = next((m for m in FALLBACK_MARKERS if m in low), None)
            if hit:
                return f"{f.name} mentions {hit}; " + _PROTECTED_WHY
            continue
        for r in rules:
            if risky_hook.matches(r, "Bash", text):
                return f"{f.name} trips risky rule {r['id']}; " + _PROTECTED_WHY
    return ""


# ---- loading -------------------------------------------------------------------------------------


def _walk(d: Path) -> tuple[list[Path], int, str]:
    """(regular files, total bytes, problem). Symlinks are counted but never followed."""
    files: list[Path] = []
    total = 0
    count = 0
    for base, dirs, names in os.walk(d, followlinks=False):
        dirs[:] = [x for x in dirs if x not in ("__pycache__",)]
        for n in names:
            p = Path(base) / n
            count += 1
            try:
                st = p.lstat()
            except OSError:
                continue
            total += st.st_size
            if stat.S_ISREG(st.st_mode):
                files.append(p)
        if count > MAX_ENTRY_FILES:
            return files, total, f"more than {MAX_ENTRY_FILES} files"
        if total > MAX_ENTRY_BYTES:
            return files, total, f"larger than {MAX_ENTRY_BYTES // (1024 * 1024)} MB"
    return files, total, ""


def _frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    out = {}
    for line in text[3:end].splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip():
            out[k.strip()] = v.strip().strip("'\"")
    return out


def _read_manifest(d: Path, kind_dir: str, name: str) -> dict:
    mf = d / catalog.MANIFEST
    if not mf.is_file():
        if kind_dir == "skills" and (d / "SKILL.md").is_file():
            # a skill written by hand without a manifest: derive one from its front matter
            fm = _frontmatter((d / "SKILL.md").read_text(encoding="utf-8", errors="replace")[:8192])
            return {"name": name, "type": "skill", "version": "0.1.0",
                    "description": fm.get("description") or f"personal skill {name}"}
        raise catalog.ManifestError(f"no {catalog.MANIFEST}")
    if mf.stat().st_size > MAX_MANIFEST_BYTES:
        raise catalog.ManifestError(f"{catalog.MANIFEST} larger than {MAX_MANIFEST_BYTES // 1024} KB")
    try:
        m = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise catalog.ManifestError(f"unreadable manifest: {e}") from e
    if not isinstance(m, dict):
        raise catalog.ManifestError("manifest is not a JSON object")
    return m


def builtin_names(catalog_entries) -> tuple[set[str], set[str]]:
    """(catalog entry names, executables the catalog's CLI tools ship)."""
    names = set(RESERVED_NAMES)
    exes: set[str] = set()
    for e in catalog_entries:
        names.add(e.name)
        if e.type == "cli":
            b = e.path / str(e.cli.get("path", "bin"))
            if b.is_dir():
                exes |= {p.name for p in b.iterdir()}
    return names, exes


def _shadow(name: str, builtins: set[str]) -> str:
    if name in builtins:
        return f"the name {name!r} is a built-in tool; pick another name"
    if name.startswith(RESERVED_PREFIX):
        return f"names starting with {RESERVED_PREFIX!r} are reserved for built-in tools; pick another"
    return ""


def _manifest_policy(m: dict, agent: str) -> str:
    """'' or why a personal manifest is refused before parsing (release 2 review S1, S2)."""
    if m.get("secrets"):
        return ("personal tools can't declare secrets (no Keychain secret is ever injected into one); "
                "remove `secrets`")
    mcp = m.get("mcp")
    if isinstance(mcp, dict):
        if mcp.get("type", "stdio") != "stdio" or "url" in mcp:
            return "personal MCP servers must be local (stdio: command + args); http/sse URLs are not allowed"
        if "headers" in mcp:
            return "personal MCP servers can't set mcp.headers"
    agents = m.get("agents")
    if agents is not None and agents != [agent]:
        return f"the manifest's agents {agents!r} do not match this folder's agent {agent!r}"
    by = m.get("created_by")
    if by is not None and by != agent:
        return f"created_by {by!r} is not this folder's agent {agent!r}"
    return ""


def _check(
    e: catalog.Entry, files: list[Path], builtins: set[str], exes: set[str], rules, rules_ok: bool
) -> str:
    """'' or why this valid-looking manifest still cannot load."""
    if len(e.description) > MAX_DESCRIPTION:
        return f"description longer than {MAX_DESCRIPTION} characters"
    if e.type == "cli":
        b = (e.path / str(e.cli.get("path", "bin"))).resolve()
        if not b.is_dir() or not b.is_relative_to(e.path):
            return f"no {e.cli.get('path', 'bin')}/ directory"
        runnable = [p for p in b.iterdir() if p.is_file() and os.access(p, os.X_OK)]
        if not runnable:
            return f"no executable file in {b.name}/ (chmod +x it)"
        for p in runnable:
            if p.name in exes or p.name.startswith(RESERVED_PREFIX):
                return f"executable {p.name!r} would shadow a built-in command; rename it"
            # personal directories go at the END of PATH: a name the system already has never runs
            other = shutil.which(p.name, path=os.environ.get("PATH", ""))
            if other and not Path(other).resolve().is_relative_to(e.path):
                return f"executable {p.name!r} is hidden by {other}; rename it"
    elif e.type == "mcp" and e.mcp.get("type", "stdio") == "stdio":
        for v in [e.mcp["command"], *e.mcp.get("args", [])]:
            v = catalog._subst(v, e)
            if v.startswith(str(e.path)) and not Path(v).exists():
                return f"{v} does not exist"
        cmd = catalog._subst(e.mcp["command"], e)
        if cmd.startswith("/") and not os.access(cmd, os.X_OK):
            return f"mcp.command {cmd} is not executable"
    elif e.type == "skill":
        sk = e.path / "SKILL.md"
        if sk.stat().st_size > MAX_SKILL_BYTES:
            return f"SKILL.md larger than {MAX_SKILL_BYTES // 1024} KB"
        fm = _frontmatter(sk.read_text(encoding="utf-8", errors="replace")[:8192])
        if not fm.get("description"):
            return "SKILL.md needs front matter with name and description (--- ... ---)"
    return _scan(files, rules, rules_ok)


def scan(
    root: Path,
    agent: str,
    catalog_entries=(),
    rules_path: Path | None = None,
) -> tuple[list[catalog.Entry], list[Status]]:
    """Every personal entry of `agent` under root/<agent>, validated. Returns (the loadable,
    enabled entries as catalog entries owned by `agent`, the status of every entry)."""
    return scan_dir(agent_dir(root, agent), agent, catalog_entries, rules_path)


def scan_dir(
    base: Path,
    agent: str,
    catalog_entries=(),
    rules_path: Path | None = None,
) -> tuple[list[catalog.Entry], list[Status]]:
    if not AGENT_RE.fullmatch(agent or ""):
        return [], []
    if not base.is_dir():
        return [], []
    builtins, exes = builtin_names(catalog_entries)
    rules, rules_ok = _protected_rules(rules_path, agent)
    entries: list[catalog.Entry] = []
    statuses: list[Status] = []
    seen: set[str] = set()
    for sub, types in (("tools", ("cli", "mcp")), ("skills", ("skill",))):
        d0 = base / sub
        if not d0.is_dir() or d0.is_symlink():
            continue
        for d in sorted(d0.iterdir()):
            if not d.is_dir() or d.name.startswith((".", "_")):
                continue

            def bad(problem: str, kind: str = "?", enabled: bool = True, desc: str = "", d=d) -> None:
                statuses.append(Status(d.name, kind, enabled, d, problem, desc))

            if d.is_symlink():
                bad("is a symlink; personal tools must be real directories")
                continue
            try:
                m = _read_manifest(d, sub, d.name)
            except (catalog.ManifestError, OSError) as err:
                bad(str(err), "skill" if sub == "skills" else "?")
                continue
            kind = m.get("type") if m.get("type") in KINDS else "?"
            enabled = m.get("enabled", True)
            desc = m.get("description") if isinstance(m.get("description"), str) else ""
            shadow = _shadow(d.name, builtins)
            if shadow:
                bad(shadow, kind, enabled is True, desc)
                continue
            if d.name in seen:
                bad("a tool or skill with this name already exists", kind, enabled is True, desc)
                continue
            policy = _manifest_policy(m, agent)
            if policy:
                bad(policy, kind, enabled is True, desc)
                continue
            # personal: always and only the owner; enabled unless switched off
            m = {**m, "agents": [agent], "enabled": enabled}
            m.setdefault("scopes", ["*"])
            try:
                e = catalog.parse_manifest_data(m, d / catalog.MANIFEST, types)
            except catalog.ManifestError as err:
                bad(str(err), kind, enabled is True, desc)
                continue
            files, _total, problem = _walk(e.path)
            problem = problem or _check(e, files, builtins, exes, rules, rules_ok)
            seen.add(e.name)
            statuses.append(Status(e.name, e.type, e.enabled, e.path, problem, e.description))
            if e.enabled and not problem:
                entries.append(e)
    return entries, statuses


# path -> ((size, mtime_ns, inode), sha256 hex): file contents are re-read only when the stat changes,
# so the per-heartbeat cost is a stat walk (release 2 review S2)
_HASH_CACHE: dict[str, tuple[tuple, str]] = {}


def content_fingerprint(d: Path) -> dict:
    """{"hash": 16 hex over every file's path and content (symlinks: their target), "files": n,
    "bytes": total}. Over the entry caps: hash "too-large"."""
    import hashlib

    h = hashlib.sha256()
    n = total = 0
    rows: list[tuple[str, str]] = []
    for base, dirs, names in os.walk(d, followlinks=False):
        dirs[:] = sorted(x for x in dirs if x != "__pycache__")
        for name in sorted(names):
            p = Path(base) / name
            try:
                stt = p.lstat()
            except OSError:
                continue
            n += 1
            total += stt.st_size
            if n > MAX_ENTRY_FILES or total > MAX_ENTRY_BYTES:
                return {"hash": "too-large", "files": n, "bytes": total}
            rel = str(p.relative_to(d))
            if stat.S_ISLNK(stt.st_mode):
                rows.append((rel, "link:" + os.readlink(p)))
                continue
            if not stat.S_ISREG(stt.st_mode):
                continue
            sig = (stt.st_size, stt.st_mtime_ns, stt.st_ino)
            hit = _HASH_CACHE.get(str(p))
            if hit is None or hit[0] != sig:
                try:
                    hit = (sig, hashlib.sha256(p.read_bytes()).hexdigest())
                except OSError:
                    continue
                _HASH_CACHE[str(p)] = hit
            rows.append((rel, hit[1] + (":x" if stt.st_mode & 0o111 else "")))
    for rel, digest in sorted(rows):
        h.update(f"{rel}\0{digest}\n".encode("utf-8", "surrogateescape"))
    return {"hash": h.hexdigest()[:16], "files": n, "bytes": total}


def summary(root: Path, agent: str) -> list[dict]:
    """Light listing for the coordinator's /status full: name, kind, enabled, plus a content
    fingerprint (hash, files, bytes) so the coordinator can tell the owner when a tool is new or
    changed. Reads the manifests and stats the files (no validation scan); contents are hashed only
    when a file's size or mtime changed, so it is cheap enough for every heartbeat."""
    out: list[dict] = []
    if not AGENT_RE.fullmatch(agent or ""):
        return out
    base = agent_dir(root, agent)
    for sub in ("tools", "skills"):
        d0 = base / sub
        try:
            dirs = sorted(d0.iterdir()) if d0.is_dir() else []
        except OSError:
            continue
        for d in dirs:
            if not d.is_dir() or d.name.startswith((".", "_")) or len(out) >= SUMMARY_MAX:
                continue
            kind, enabled = ("skill" if sub == "skills" else "?"), True
            try:
                m = json.loads((d / catalog.MANIFEST).read_text(encoding="utf-8"))
                if isinstance(m, dict):
                    kind = m.get("type") if m.get("type") in KINDS else kind
                    enabled = m.get("enabled", True) is True
            except (OSError, ValueError):
                pass
            out.append({"name": d.name[:64], "kind": kind, "enabled": enabled, **content_fingerprint(d)})
    return out


# ---- the harbor-tools CLI ------------------------------------------------------------------------

EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_NOT_FOUND = 0, 2, 4, 6

CLI_TEMPLATE = """#!/bin/zsh
# {name}: {description}
# A personal tool {agent} built with harbor-tools. Edit freely: any language, any commands you can
# run yourself. JSON out is easiest to read back. Test it by running this file directly.
set -euo pipefail
case ${{1:-}} in
  -h|--help|"")
    print -r -- 'usage: {name} <args>'
    exit 0
    ;;
esac
print -r -- '{{"ok": true}}'
"""

MCP_TEMPLATE = '''"""{name}: {description}

A personal MCP server {agent} built with harbor-tools (stdio, newline-delimited JSON-RPC 2.0,
standard library only). Started by each session as `${{HARBOR_PYTHON}} -I server.py`. Add tools to
TOOLS and their code to call(). Log to stderr only. Test: printf '%s\\n' \\
  '{{"jsonrpc":"2.0","id":1,"method":"tools/list"}}' | python3 server.py
"""

import json
import sys

SERVER_INFO = {{"name": "{name}", "version": "0.1.0"}}
TOOLS = [
    {{
        "name": "hello",
        "description": "Example tool: says hello to `who`. Replace it.",
        "inputSchema": {{"type": "object", "properties": {{"who": {{"type": "string"}}}}}},
    }}
]


def call(name, args):
    if name == "hello":
        return "hello " + str(args.get("who") or "there")
    raise ValueError("unknown tool " + name)


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None  # a notification
    if method == "initialize":
        version = (msg.get("params") or {{}}).get("protocolVersion") or "2025-06-18"
        result = {{"protocolVersion": version, "capabilities": {{"tools": {{}}}}, "serverInfo": SERVER_INFO}}
    elif method == "tools/list":
        result = {{"tools": TOOLS}}
    elif method == "tools/call":
        p = msg.get("params") or {{}}
        try:
            text, err = call(p.get("name"), p.get("arguments") or {{}}), False
        except Exception as e:  # report to the model, never crash the server
            text, err = "error: " + str(e), True
        result = {{"content": [{{"type": "text", "text": str(text)}}], "isError": err}}
    elif method == "ping":
        result = {{}}
    else:
        return {{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32601, "message": "unknown method"}}}}
    return {{"jsonrpc": "2.0", "id": mid, "result": result}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            out = handle(json.loads(line))
        except ValueError:
            out = {{"jsonrpc": "2.0", "id": None, "error": {{"code": -32700, "message": "parse error"}}}}
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
'''

SKILL_TEMPLATE = """---
name: {name}
description: {description}
---

# {name}

What this skill is for, when to use it, and the steps to follow. Written by {agent} with
harbor-tools; edit freely.
"""


def _out(obj: dict, code: int = EXIT_OK) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=1))
    return code


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _context(args) -> tuple[Path, str]:
    agent = (args.agent or os.environ.get("HARBOR_TOOLS_AGENT") or os.environ.get("HARBOR_AGENT_NAME") or "")
    agent = agent.strip()
    if args.dir:
        return Path(args.dir), agent
    env_dir = os.environ.get("HARBOR_AGENT_TOOLS_DIR", "").strip()
    if env_dir and not args.agent:
        return Path(env_dir), agent
    root = Path(os.environ.get("HARBOR_PERSONAL_TOOLS_DIR", "").strip() or default_root())
    return agent_dir(root, agent), agent


def _catalog_entries():
    env = os.environ.get("HARBOR_CATALOG_DIR", "").strip()
    entries, _w = catalog.load(Path(env) if env else catalog.default_root())
    return entries


def _rules_path() -> Path | None:
    from agent_harbor.worker import ask_park

    return ask_park.rules_path()


def _statuses(base: Path, agent: str) -> list[Status]:
    _e, st = scan_dir(base, agent, _catalog_entries(), _rules_path())
    return st


def _find(base: Path, name: str) -> Path | None:
    for sub in ("tools", "skills"):
        d = base / sub / name
        if d.is_dir() and not d.is_symlink():
            return d
    return None


def cmd_new(base: Path, agent: str, args) -> int:
    name, kind = args.name, args.kind
    if not catalog.NAME_RE.fullmatch(name):
        return _out({"ok": False, "error": "bad_name",
                     "message": "use lowercase letters, digits and '-' (max 64)"}, EXIT_USAGE)
    builtins, _exes = builtin_names(_catalog_entries())
    shadow = _shadow(name, builtins)
    if shadow:
        return _out({"ok": False, "error": "shadows_builtin", "message": shadow}, EXIT_REFUSED)
    if _find(base, name) is not None:
        return _out({"ok": False, "error": "exists", "message": f"{name} already exists; "
                     f"edit it, or harbor-tools remove {name} first"}, EXIT_REFUSED)
    desc = (args.description or f"TODO: what {name} does and how to call it").strip()[:MAX_DESCRIPTION]
    fmt = {"name": name, "description": desc.replace("\n", " "), "agent": agent or "the agent"}
    d = base / ("skills" if kind == "skill" else "tools") / name
    d.mkdir(parents=True, mode=0o700)
    manifest = {
        "name": name,
        "description": desc,
        "version": "0.1.0",
        "type": kind,
        "enabled": True,
        "scopes": ["*"],
        "agents": [agent],
        "created_by": agent,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if kind == "cli":
        (d / "bin").mkdir(mode=0o700)
        exe = d / "bin" / name
        exe.write_text(CLI_TEMPLATE.format(**fmt), encoding="utf-8")
        exe.chmod(0o700)
        manifest["cli"] = {"path": "bin"}
        edit = [str(exe)]
        test = f"{exe} --help"
    elif kind == "mcp":
        srv = d / "server.py"
        srv.write_text(MCP_TEMPLATE.format(**fmt), encoding="utf-8")
        manifest["mcp"] = {
            "command": catalog.PYTHON_VAR,
            "args": ["-I", catalog.ENTRY_DIR_VAR + "/server.py"],
        }
        edit = [str(srv)]
        test = ("printf '%s\\n' '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}' | "
                f"python3 {srv}")
    else:
        sk = d / "SKILL.md"
        sk.write_text(SKILL_TEMPLATE.format(**fmt), encoding="utf-8")
        edit = [str(sk)]
        test = f"harbor-tools show {name}"
    _write_json(d / catalog.MANIFEST, manifest)
    return _out({
        "ok": True,
        "name": name,
        "kind": kind,
        "path": str(d),
        "edit": edit + [str(d / catalog.MANIFEST)],
        "test": test,
        "next": (f"Edit the files, test it, run `harbor-tools show {name}` to check it loads, then tell "
                 "Owner what you built. It is in your next sessions (no review, no install)."),
    })


def cmd_list(base: Path, agent: str, _args) -> int:
    st = _statuses(base, agent)
    return _out({"ok": True, "agent": agent, "dir": str(base), "tools": [s.as_dict() for s in st],
                 "note": LIMIT_NOTE})


def cmd_show(base: Path, agent: str, args) -> int:
    st = next((s for s in _statuses(base, agent) if s.name == args.name), None)
    d = _find(base, args.name)
    if st is None or d is None:
        return _out({"ok": False, "error": "not_found", "message": f"no personal tool {args.name}"},
                    EXIT_NOT_FOUND)
    try:
        manifest = json.loads((d / catalog.MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    files, total, _p = _walk(d)
    return _out({"ok": True, **st.as_dict(), "manifest": manifest, "bytes": total,
                 "files": sorted(str(f.relative_to(d)) for f in files)[:200]})


def cmd_toggle(base: Path, agent: str, args, on: bool) -> int:
    d = _find(base, args.name)
    if d is None:
        return _out({"ok": False, "error": "not_found", "message": f"no personal tool {args.name}"},
                    EXIT_NOT_FOUND)
    mf = d / catalog.MANIFEST
    try:
        if mf.is_file():
            m = json.loads(mf.read_text(encoding="utf-8"))
        else:
            m = _read_manifest(d, d.parent.name, d.name)
    except (OSError, ValueError, catalog.ManifestError) as e:
        return _out({"ok": False, "error": "bad_manifest", "message": str(e)}, EXIT_REFUSED)
    if not isinstance(m, dict):
        return _out({"ok": False, "error": "bad_manifest", "message": "manifest is not a JSON object"},
                    EXIT_REFUSED)
    m["enabled"] = on
    _write_json(mf, m)
    st = next((s for s in _statuses(base, agent) if s.name == args.name), None)
    return _out({"ok": True, "name": args.name, "enabled": on,
                 "problem": (st.problem or None) if st else None,
                 "note": "takes effect in your next session"})


def cmd_remove(base: Path, _agent: str, args) -> int:
    d = _find(base, args.name)
    if d is None:
        return _out({"ok": False, "error": "not_found", "message": f"no personal tool {args.name}"},
                    EXIT_NOT_FOUND)
    trash = base / "trash"
    trash.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = trash / f"{d.parent.name}-{args.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while dest.exists():
        n += 1
        dest = dest.with_name(f"{dest.name.split('~')[0]}~{n}")
    shutil.move(str(d), str(dest))
    return _out({"ok": True, "name": args.name, "moved_to": str(dest),
                 "note": f"restore with: mv {dest} {d}"})


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="harbor-tools",
        description="Build and manage your own tools and skills. " + LIMIT_NOTE,
        allow_abbrev=False,
    )
    p.add_argument("--agent", help="whose tools (default: this session's agent)")
    p.add_argument("--dir", help=argparse.SUPPRESS)  # tests and admin: the agent's directory itself
    sub = p.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new", help="scaffold a new tool or skill", allow_abbrev=False)
    n.add_argument("name")
    n.add_argument("--kind", choices=KINDS, required=True)
    n.add_argument("--description", "-d", default="")
    sub.add_parser("list", help="your tools and skills, with what loads")
    for c, h in (("show", "details and why it does or does not load"), ("enable", "turn it on"),
                 ("disable", "turn it off"), ("remove", "move it to the trash folder")):
        sub.add_parser(c, help=h).add_argument("name")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base, agent = _context(args)
    if not agent and not args.dir:
        return _out({"ok": False, "error": "no_agent",
                     "message": "no agent name (HARBOR_TOOLS_AGENT); pass --agent NAME"}, EXIT_USAGE)
    if not agent:
        agent = base.name
    if not AGENT_RE.fullmatch(agent):
        return _out({"ok": False, "error": "bad_agent", "message": f"invalid agent name {agent!r}"},
                    EXIT_USAGE)
    if args.cmd == "new":
        return cmd_new(base, agent, args)
    if args.cmd == "list":
        return cmd_list(base, agent, args)
    if args.cmd == "show":
        return cmd_show(base, agent, args)
    if args.cmd in ("enable", "disable"):
        return cmd_toggle(base, agent, args, args.cmd == "enable")
    return cmd_remove(base, agent, args)


if __name__ == "__main__":
    sys.exit(main())
