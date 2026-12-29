"""Worker settings (worker side only; the coordinator never imports this package)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.config import (
    DEFAULT_API_PORT,
    DEFAULT_LAN_URL,
    HOME_LAN_SUBNETS,
    PINNED_CLAUDE_VERSION,
    TAILSCALE_IP,
    parse_subnets,
)
from agent_harbor.worker.local_runtime import LocalConfig


def _personal_tools_default() -> Path:
    from agent_harbor.worker.personal_tools import default_root

    return default_root()


@dataclass(frozen=True)
class WorkerConfig:
    coordinator_url: str = f"http://{TAILSCALE_IP}:{DEFAULT_API_PORT}"
    workspaces_root: Path = Path.home() / "agent-workspaces" / "conversations"
    claude_bin: str = str(Path.home() / ".local" / "bin" / "claude")
    pinned_version: str = PINNED_CLAUDE_VERSION
    model: str = "opus"
    # Task 0143b (by design): no turn limit and no
    # per-run dollar limit on any Claude Code session. These run on his subscription; the only
    # dollar guard is the $100/month direct API budget (usage/budget.py). Timeouts stay.
    run_timeout_s: int = 900
    poll_interval_s: float = 5.0
    heartbeat_interval_s: float = 30.0
    progress_interval_s: float = 30.0
    caffeinate: str | None = "/usr/bin/caffeinate"
    keychain_service: str = "agent-harbor-worker-token"
    # Project directories Claude may read besides the conversation dir (--add-dir). Empty in
    # Phase 1; set by the owner only, via HARBOR_APPROVED_PROJECT_DIRS (colon-separated, absolute).
    approved_project_dirs: tuple[str, ...] = ()
    # Phase 2 journal: written before anything is reported, replayed on (re)start and reconnect.
    journal_path: Path = Path.home() / "agent-system" / "journal.sqlite"
    # Write-capable development tasks (policy: off unless the owner enables them per worker with
    # HARBOR_DEV_ENABLED=1; the coordinator also only creates them for registered projects).
    dev_enabled: bool = False
    dev_root: Path = Path.home() / "agent-workspaces"  # <dev_root>/<project>/worktrees/task-<id>
    gateway_host: str = "harbor@mini"  # authoritative Git gateway (harbor-shell, worker key)
    # Review S3 (2026-10-27): ordered gateway candidates, LAN first (HARBOR_GATEWAY_HOST may be a
    # comma-separated list, e.g. the MacBook's "harbor@mac-mini.local,harbor@100.64.0.10").
    # With more than one, each dev/review task probes them in order (short connect timeout) and uses
    # the first that answers; with one (the mini: harbor@localhost) nothing is probed.
    gateway_hosts: tuple[str, ...] = ()
    gateway_connect_timeout_s: int = 5
    # Set at start when `sudo -n -u harbor` works for this user (the temporary sudoers rule
    # is still there): dev and review are then forced off (worker/coding_gate.py).
    harbor_sudo_open: bool | None = None
    # Task 0034: HARBOR_ACCEPT_HARBOR_SUDO=1 keeps dev/review on
    # while that rule exists (a warning is logged; /status full shows the gate "open, accepted").
    harbor_sudo_accepted: bool = False
    # Review fix 7 (night 1): the acceptance counts only while install-mini.sh's marker file is
    # there too (`--enable-dev --accept-harbor-sudo` writes it; an install that finds the rule gone
    # deletes it). A plist edited by hand to "1" without the marker is not accepted.
    harbor_sudo_accept_marker: Path = Path.home() / "agent-harbor" / "config" / "coding-accept-harbor-sudo"
    ssh_key: Path = Path.home() / ".ssh" / "agent-harbor-worker"
    git_ssh_command: str | None = None  # default: ssh -i <ssh_key> -o IdentitiesOnly=yes -o BatchMode=yes
    # Worker-specific GIT_CONFIG_GLOBAL: identity only, no credential helper, nothing included,
    # so the owner's personal GitHub credentials are never used.
    git_config_path: Path = Path.home() / "agent-system" / "config" / "worker.gitconfig"
    dev_run_timeout_s: int = 3600
    # Phase 3 review tasks (off unless the owner sets HARBOR_REVIEW_ENABLED=1; needs the same
    # gateway key as dev tasks): exact sha in worktree review-<id>, the project's test command,
    # Claude (opus) with a --json-schema verdict, review/<id>-<slug> pushed on approve.
    review_enabled: bool = False
    review_model: str = "opus"  # evaluation is always Opus (CLAUDE.md Rule 3)
    review_run_timeout_s: int = 3600
    test_timeout_s: int = 1800
    # Phase 4 context builder: characters of assembled context per run (~4 chars per token).
    context_budget_chars: int = 24_000
    # Phase 5 local models (off unless HARBOR_LOCAL_ENABLED=1; see worker/local_runtime.py).
    local: LocalConfig = field(default_factory=LocalConfig)
    # Night 2026-10-26 (sandbox removed, the design notes). Every Claude session runs with
    # --dangerously-skip-permissions as this unix user; what it did is recorded by the audit hook.
    # agent_name: this worker's agent name for the tools/skills catalog (e.g. "shelly", "inky",
    # "family:andy"); the coordinator's agent_id (mini-worker / macbook-worker) also matches.
    agent_name: str = ""
    # The tools/skills catalog (tools/ and skills/ of the repo). None: HARBOR_CATALOG_DIR, then the
    # copy packaged with the installed app, then the source checkout (worker/catalog.py).
    catalog_dir: Path | None = None
    # review fix wave B (8): fallback for catalog secrets whose Keychain copy is missing (mini over
    # SSH); only keys listed in worker/keychain.SECRETS_FALLBACK_KEYS are read. HARBOR_HOME overrides.
    secrets_env_path: Path = Path.home() / "agent-harbor" / "config" / "secrets.env"
    # JSON-lines audit log of every tool call (internal disk, app log dir), rotated at the cap.
    audit_log_path: Path = Path.home() / "agent-system" / "logs" / "claude-audit.jsonl"
    audit_max_bytes: int = 10 * 1024 * 1024
    audit_keep: int = 3
    # Per-session generated files (the enabled skills under <dir>/.claude/skills); no secrets.
    session_root: Path = Path.home() / "agent-system" / "sessions"
    # task 0074: the agents' own tools and skills (worker/personal_tools.py): <root>/<agent>/tools,
    # .../skills. Mini ~/agent-harbor/agent-tools, MacBook ~/agent-system/agent-tools (internal disk).
    personal_tools_root: Path = field(default_factory=lambda: _personal_tools_default())
    # ---- WP4: LAN first, Tailscale fallback; project directories ------------------------------
    # coordinator_url stays the Tailscale (or loopback) URL. When it is not loopback, the worker
    # first tries this LAN URL (resolved address must be in lan_subnets, and the server must prove
    # it holds this worker's token before the token is sent); "" turns the LAN path off.
    coordinator_lan_url: str = DEFAULT_LAN_URL
    lan_subnets: tuple[str, ...] = HOME_LAN_SUBNETS
    lan_probe_timeout_s: float = 2.0
    lan_retry_s: float = 300.0  # while on Tailscale, try the LAN path again this often
    # Roots whose direct subdirectories are projects. A project topic's working directory must be
    # one of them. MacBook: ~/Projects (default). Mini: HARBOR_PROJECTS_ROOTS=/Volumes/HomeData/Projects.
    projects_roots: tuple[str, ...] = (str(Path.home() / "Projects"),)
    projects_report_interval_s: float = 600.0  # heartbeat carries the listing this often
    # ---- task 0130 (WP1): the chat lane (lanes.py) ---------------------------------------------
    # "" = a normal worker. "chat" = the mini's chat lane process (`agent-harbor worker --lane chat`,
    # agent id mini-chat from its own token): leases only chat-lane tasks through a long-poll of
    # `lease_wait_s`, runs at most one Claude at a time, and before each lease checks memory (pressure
    # normal and at least `lane_min_free_gib` available, the local-runtime guard's numbers); short of
    # that it reports a hold and the batch worker serves chat meanwhile.
    lane: str = ""
    lease_wait_s: float = 25.0
    lane_min_free_gib: float = 4.0

    def gateway_candidates(self) -> tuple[str, ...]:
        return self.gateway_hosts or (self.gateway_host,)

    def ssh_command(self) -> str:
        if self.git_ssh_command:
            return self.git_ssh_command
        return f"ssh -i {self.ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> WorkerConfig:
        env = os.environ if env is None else env
        kw: dict = {}
        if env.get("HARBOR_HOME"):
            kw["secrets_env_path"] = Path(env["HARBOR_HOME"]) / "config" / "secrets.env"
        if env.get("HARBOR_COORDINATOR_URL"):
            kw["coordinator_url"] = env["HARBOR_COORDINATOR_URL"].rstrip("/")
        if env.get("HARBOR_CLAUDE_BIN"):
            kw["claude_bin"] = env["HARBOR_CLAUDE_BIN"]
        if env.get("HARBOR_WORKSPACES_ROOT"):
            kw["workspaces_root"] = Path(env["HARBOR_WORKSPACES_ROOT"])
        if env.get("HARBOR_CLAUDE_MODEL"):
            kw["model"] = env["HARBOR_CLAUDE_MODEL"]
        if env.get("HARBOR_APPROVED_PROJECT_DIRS"):
            dirs = tuple(d for d in env["HARBOR_APPROVED_PROJECT_DIRS"].split(":") if d)
            if any(not d.startswith("/") for d in dirs):
                raise ValueError("HARBOR_APPROVED_PROJECT_DIRS entries must be absolute paths")
            kw["approved_project_dirs"] = dirs
        if env.get("HARBOR_JOURNAL_PATH"):
            kw["journal_path"] = Path(env["HARBOR_JOURNAL_PATH"])
        if env.get("HARBOR_DEV_ENABLED"):
            kw["dev_enabled"] = env["HARBOR_DEV_ENABLED"].strip() == "1"
        if env.get("HARBOR_REVIEW_ENABLED"):
            kw["review_enabled"] = env["HARBOR_REVIEW_ENABLED"].strip() == "1"
        if env.get("HARBOR_ACCEPT_HARBOR_SUDO"):
            kw["harbor_sudo_accepted"] = env["HARBOR_ACCEPT_HARBOR_SUDO"].strip() == "1"
        if env.get("HARBOR_ACCEPT_HARBOR_SUDO_MARKER"):  # tests; the default is the installer's path
            kw["harbor_sudo_accept_marker"] = Path(env["HARBOR_ACCEPT_HARBOR_SUDO_MARKER"])
        if env.get("HARBOR_CONTEXT_BUDGET_CHARS"):
            kw["context_budget_chars"] = int(env["HARBOR_CONTEXT_BUDGET_CHARS"])
            if not 1_000 <= kw["context_budget_chars"] <= 400_000:
                raise ValueError("HARBOR_CONTEXT_BUDGET_CHARS must be between 1000 and 400000")
        if env.get("HARBOR_GATEWAY_HOST"):
            hosts = tuple(h.strip() for h in env["HARBOR_GATEWAY_HOST"].split(","))
            for host in hosts:
                if not host or any(ch.isspace() for ch in host) or host.startswith("-") or ":" in host:
                    raise ValueError("HARBOR_GATEWAY_HOST must be user@host[,user@host...]")
            if len(set(hosts)) != len(hosts):
                raise ValueError("HARBOR_GATEWAY_HOST lists a host twice")
            kw["gateway_host"] = hosts[0]
            if len(hosts) > 1:
                kw["gateway_hosts"] = hosts
        if env.get("HARBOR_PINNED_CLAUDE_VERSION"):  # per-machine pin (default PINNED_CLAUDE_VERSION)
            kw["pinned_version"] = env["HARBOR_PINNED_CLAUDE_VERSION"].strip()
        if env.get("HARBOR_AGENT_NAME"):
            kw["agent_name"] = env["HARBOR_AGENT_NAME"].strip()
        if env.get("HARBOR_CATALOG_DIR"):
            kw["catalog_dir"] = Path(env["HARBOR_CATALOG_DIR"])
        if env.get("HARBOR_AUDIT_LOG"):
            kw["audit_log_path"] = Path(env["HARBOR_AUDIT_LOG"])
        if env.get("HARBOR_SESSION_ROOT"):
            kw["session_root"] = Path(env["HARBOR_SESSION_ROOT"])
        if env.get("HARBOR_PERSONAL_TOOLS_DIR"):
            if not env["HARBOR_PERSONAL_TOOLS_DIR"].startswith("/"):
                raise ValueError("HARBOR_PERSONAL_TOOLS_DIR must be an absolute path")
            kw["personal_tools_root"] = Path(env["HARBOR_PERSONAL_TOOLS_DIR"])
        kw["local"] = LocalConfig.from_env(env)
        lane = (env.get("HARBOR_WORKER_LANE") or "").strip()
        if lane:
            kw.update(lane_config(lane, env, kw))
        # WP4
        if "HARBOR_COORDINATOR_LAN_URL" in env:
            lan = env["HARBOR_COORDINATOR_LAN_URL"].strip().rstrip("/")
            kw["coordinator_lan_url"] = "" if lan.lower() in ("", "off", "0") else lan
        if env.get("HARBOR_LAN_SUBNETS"):
            kw["lan_subnets"] = parse_subnets(env["HARBOR_LAN_SUBNETS"])
        if env.get("HARBOR_LAN_RETRY_S"):
            kw["lan_retry_s"] = float(env["HARBOR_LAN_RETRY_S"])
        if env.get("HARBOR_PROJECTS_ROOTS"):
            roots = tuple(d for d in env["HARBOR_PROJECTS_ROOTS"].split(":") if d)
            if any(not d.startswith("/") for d in roots):
                raise ValueError("HARBOR_PROJECTS_ROOTS entries must be absolute paths")
            kw["projects_roots"] = roots
        return cls(**kw)


def lane_config(lane: str, env: Mapping[str, str], kw: Mapping) -> dict:
    """Task 0130: settings of a lane process. Its own Keychain item and journal (two processes
    never share a journal file); dev, review, local models and file_enrich stay with the batch
    worker. HARBOR_KEYCHAIN_SERVICE / HARBOR_JOURNAL_PATH still override."""
    if lane != "chat":
        raise ValueError("HARBOR_WORKER_LANE must be 'chat' (or unset)")
    out: dict = {
        "lane": lane,
        "keychain_service": env.get("HARBOR_KEYCHAIN_SERVICE") or "agent-harbor-chat-token",
        "dev_enabled": False,
        "review_enabled": False,
        "local": LocalConfig(),
    }
    if "journal_path" not in kw:
        out["journal_path"] = Path.home() / "agent-system" / "journal-chat.sqlite"
    if env.get("HARBOR_LEASE_WAIT_S"):
        out["lease_wait_s"] = float(env["HARBOR_LEASE_WAIT_S"])
        if not 0 < out["lease_wait_s"] <= 30:
            raise ValueError("HARBOR_LEASE_WAIT_S must be in (0, 30]")
    return out
