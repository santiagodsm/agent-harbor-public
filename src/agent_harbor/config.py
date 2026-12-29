"""Typed settings shared by the coordinator and the worker.

No subprocess, no network, no secrets in defaults. The coordinator (a LaunchAgent of
`miniowner` since 2026-10-26) reads its secrets from `~/agent-harbor/config/secrets.env`
(0600); workers read their bearer token from the macOS Keychain (see
`agent_harbor.worker.keychain`).
"""

from __future__ import annotations

import ipaddress
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.agents import AGENTS
from agent_harbor.personal import SETTINGS

# The version on the mini with Full Disk Access granted (TCC); the worker refuses any other.
# A machine can override it with HARBOR_PINNED_CLAUDE_VERSION in its worker plist (deliberate updates).
PINNED_CLAUDE_VERSION = "2.1.311"
PROTOCOL_VERSION = 1  # Phase 2 adds endpoints (journal/replay, evidence) but no breaking change
AUTHORIZED_USER_ID = SETTINGS.telegram_user_id
TAILSCALE_IP = SETTINGS.tailscale_ip
TAILSCALE_PEER = SETTINGS.tailscale_name  # MagicDNS name of the mini (first label of DNSName)
DEFAULT_API_PORT = 8740

# secrets.env key -> the worker identity that token proves. Identity is the token, never a name
# the worker claims in a request body.
WORKER_TOKEN_KEYS: dict[str, str] = {
    "COORDINATOR_API_TOKEN_MINI_WORKER": "mini-worker",
    "COORDINATOR_API_TOKEN_MACBOOK_WORKER": "macbook-worker",
    # task 0130 (WP1): Shelly's chat lane on the mini (agent_harbor.lanes). Not in agents.json, so not
    # in AGENT_LABELS / KNOWN_AGENTS: routing, /status rows and explicit targets are unchanged.
    "COORDINATOR_API_TOKEN_MINI_CHAT": "mini-chat",
}
# Descriptive labels from the agent registry (agents.json): "Mac mini agent Shelly". The worker passes
# it to its Claude session; chat replies use agents.display_name ("🐢 Shelly").
AGENT_LABELS: dict[str, str] = {a: p.self_label for a, p in AGENTS.items() if a in WORKER_TOKEN_KEYS.values()}
KNOWN_AGENTS = tuple(AGENT_LABELS)

# ---- WP4 (night 2026-10-26): networking (LAN first, Tailscale fallback) and /projects ---------
# The coordinator binds every IPv4 interface (the LAN address can change via DHCP) and admits a
# request only from these source networks; every /v1 request also needs a valid worker token.
# Nothing here touches a firewall, pf or any system setting.
MINI_LAN_HOST = SETTINGS.lan_host  # Bonjour name; the worker tries it first
DEFAULT_LAN_URL = f"http://{MINI_LAN_HOST}:{DEFAULT_API_PORT}"
# The mini's home LAN (harbor.toml, mac_mini.lan_subnets). Override with
# HARBOR_LAN_SUBNETS (comma-separated CIDRs) on the coordinator and the workers if the router changes.
HOME_LAN_SUBNETS: tuple[str, ...] = SETTINGS.lan_subnets
TAILNET_SUBNETS: tuple[str, ...] = ("100.64.0.0/10",)  # Tailscale CGNAT range
LOOPBACK_SUBNETS: tuple[str, ...] = ("127.0.0.0/8",)
# External data volume (fail closed when absent; never an internal substitute directory)
HOMEDATA_MOUNT = Path("/Volumes/HomeData")
HOMEDATA_UUID = SETTINGS.volume_uuid
MINI_PROJECTS_ROOT = HOMEDATA_MOUNT / "Projects"
# task 0064: project folders on the mini's internal disk (privacy-protected ~/Documents; the coordinator
# and worker Python has Full Disk Access). Listed next to HomeData only when configured
# (HARBOR_LOCAL_PROJECTS_ROOTS in the coordinator plist), so tests never read a real home folder.
MINI_LOCAL_PROJECTS_ROOT = SETTINGS.mini_home / "Documents" / "Projects"
# Directories under the mini's Projects root that are not projects (worker conversation dirs)
PROJECTS_EXCLUDE: tuple[str, ...] = ("conversations",)


def parse_subnets(text: str) -> tuple[str, ...]:
    """Comma-separated CIDRs -> normalized tuple. Refuses anything that would admit everyone."""
    out: list[str] = []
    for raw in text.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError as e:
            raise ConfigError(f"not a network: {raw!r}") from e
        if net.prefixlen < 8:
            raise ConfigError(f"network {raw} is too broad for the worker API allowlist")
        out.append(str(net))
    return tuple(out)


# WP1 (2026-10-26): the app root on the mini's internal disk, owned by miniowner.
DEFAULT_HARBOR_HOME = SETTINGS.mini_home / "agent-harbor"
# HomeData mount/UUID: HOMEDATA_MOUNT / HOMEDATA_UUID in the WP4 block above (one definition).
MERGE_TRANSPORTS = ("ssh", "sudo", "direct")


class ConfigError(RuntimeError):
    """Configuration or secrets are missing or unsafe. Fail closed."""


def parse_env_file(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines (comments, blanks, `export ` prefix and surrounding quotes allowed)."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def read_secrets_env(path: Path, *, check_mode: bool = True) -> dict[str, str]:
    """Read secrets.env, refusing it unless it is a regular file owned by us with mode 0600."""
    try:
        st = path.stat()
    except FileNotFoundError as e:
        raise ConfigError(f"{path} does not exist") from e
    if check_mode:
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{path} is not a regular file")
        if st.st_uid != os.getuid():
            raise ConfigError(f"{path} is not owned by the current user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise ConfigError(f"{path} must be mode 0600 (is {oct(stat.S_IMODE(st.st_mode))})")
    return parse_env_file(path.read_text())


@dataclass(frozen=True)
class CoordinatorSecrets:
    telegram_token: str
    worker_tokens: dict[str, str]  # token -> agent_id
    # W10: the personal bot's harbor-files caller token (HARBOR_FILES_TOKEN); None = API off
    files_token: str | None = None

    def redaction_values(self) -> list[str]:
        return [self.telegram_token, *self.worker_tokens, *([self.files_token] if self.files_token else [])]


def coordinator_secrets(values: Mapping[str, str]) -> CoordinatorSecrets:
    tg = values.get("TELEGRAM_BOT_TOKEN", "")
    if not tg:
        raise ConfigError("TELEGRAM_BOT_TOKEN missing from secrets.env")
    tokens: dict[str, str] = {}
    for key, agent in WORKER_TOKEN_KEYS.items():
        tok = values.get(key, "")
        if not tok:
            continue  # that worker simply cannot authenticate (fail closed)
        if len(tok) < 32:
            raise ConfigError(f"{key} is too short (need >= 32 chars)")
        if tok in tokens:
            raise ConfigError(f"{key} duplicates another worker token")
        tokens[tok] = agent
    # W10: optional; a missing or short token only switches the files API off (never a start failure)
    files_token = values.get("HARBOR_FILES_TOKEN", "") or None
    if files_token is not None and len(files_token) < 32:
        files_token = None
    return CoordinatorSecrets(telegram_token=tg, worker_tokens=tokens, files_token=files_token)


@dataclass(frozen=True)
class CoordinatorConfig:
    home: Path = DEFAULT_HARBOR_HOME
    authorized_user_id: int = AUTHORIZED_USER_ID
    # WP4: every IPv4 interface (LAN + Tailscale + loopback); admission is the app-level source
    # allowlist below plus the worker token (api.py). HARBOR_BIND_HOSTS can still pin addresses.
    bind_hosts: tuple[str, ...] = ("0.0.0.0",)
    api_port: int = DEFAULT_API_PORT
    heartbeat_timeout_s: int = 90  # missed-heartbeat threshold: worker -> unreachable, tasks -> reconciling
    lease_seconds: int = 900
    # A reconciling task is reported to the owner only after this long (or at once when the
    # worker's journal shows an ambiguous outcome). Nothing is ever rerun automatically.
    reconcile_attention_s: int = 1800
    poll_timeout_s: int = 30
    # Phase 3: a Telegram approval for a high-risk merge is valid this long (single use).
    approval_ttl_s: int = 86400
    # request_changes rounds before the change is blocked and the owner is asked
    max_review_rounds: int = 3
    # the merge gate (installed in harbor's bin by scripts/bootstrap-harbor.sh); how the
    # coordinator reaches it is set in the WP1 runtime block below (harbor_merge_via)
    harbor_merge_bin: Path = Path("/Users/harbor/bin/harbor-merge")
    # Phase 4 summary rollover: once a conversation's Claude session reaches either threshold
    # (turns summed from the JSON results, or the last run's input context in tokens), the next
    # run summarizes it and continues in a fresh session seeded with that summary.
    rollover_turns: int = 60
    rollover_tokens: int = 150_000
    # All Agents: requests starting with @all always go through a worker-run planning step;
    # with this on, every All Agents request does.
    all_agents_planning: bool = False
    # task 0143b: no cap on the number of child tasks a plan may spawn (was max_children 6)
    # Phase 5 /status: where the nightly backups are (read by name only, with a timeout; fail
    # closed when absent). Since 2026-10-26: plain encrypted files on HomeData (WP1 block below).
    backup_staging: Path = Path("/Volumes/HomeData/agent-harbor/backups")

    # ---- WP1 runtime migration (2026-10-26): coordinator as miniowner LaunchAgent -----------
    # Kept in one block to ease merging with the other night work packages.
    # Internal-disk copy of the newest backups (the MacBook pull reads it; /status falls back to it
    # when HomeData does not answer).
    backup_outbox: Path | None = None  # None: <home>/backups/outbox
    # Every HomeData access from the coordinator is bounded by this (agent_harbor.homedata_io).
    homedata_timeout_s: float = 5.0
    # How the coordinator (miniowner) reaches harbor-merge (runs as harbor):
    #   ssh    = forced-command key into harbor (harbor-shell coordinator-merge); the default
    #   sudo   = `sudo -n -u harbor` (temporary night rule only; must not be needed after it)
    #   direct = exec harbor-merge as the current user (tests, or a coordinator running as harbor)
    harbor_merge_via: str = "ssh"
    harbor_merge_ssh_target: str = "harbor@127.0.0.1"
    harbor_merge_ssh_key: Path | None = None  # None: <home>/config/coordinator-merge
    harbor_merge_known_hosts: Path | None = None  # None: <home>/config/known_hosts
    # ---- WP4: source allowlist and /projects (see the WP4 block at the top of this module) ----
    lan_subnets: tuple[str, ...] = HOME_LAN_SUBNETS
    tailnet_subnets: tuple[str, ...] = TAILNET_SUBNETS
    projects_root: Path = MINI_PROJECTS_ROOT  # the mini's projects (directories), on HomeData
    homedata_mount: Path = HOMEDATA_MOUNT
    homedata_uuid: str = HOMEDATA_UUID
    projects_list_timeout_s: float = 5.0  # HomeData listing runs in a thread with this timeout
    # task 0064: more mini project roots, not on HomeData (no volume check; same thread + timeout)
    local_projects_roots: tuple[Path, ...] = ()
    # ---- task 0015 (2026-10-27): selfheal incidents -> the Telegram topic "Selfheal" ----------
    # selfheal's notify() drops one JSON file per alert here (internal disk); the coordinator
    # ingests it in a thread, moves it to done/ (bad/ if unusable) and prunes after keep_days.
    incident_spool: Path | None = None  # None: <home>/spool/incidents
    selfheal_dir: Path = SETTINGS.mini_home / "selfheal"  # read only: logs/, state/claude-*.txt
    # Pushover fallback when Telegram does not deliver an incident: selfheal's own "Mac Mini" app
    # keys (KEY=VALUE file, read on demand, never logged). Sent over HTTPS, no process started.
    pushover_env: Path = SETTINGS.mini_home / "agent-harbor" / "config" / "pushover.env"
    incident_scan_s: float = 10.0
    incident_pushover_after_s: float = 120.0
    incident_mute_s: int = 6 * 3600
    incident_keep_days: int = 30
    # ---- task 0040 (night 1 W8): personal agent engine core (agent_harbor.engine) -------------
    engine_tick_s: float = 30.0  # PERSONAL_AGENT 2.1: the scheduler tick
    # ---- task 0047 (W13): matters, the Matters topic and the daily digest -------------------------
    matters_scan_s: float = 15.0  # cards, wakes and the digest check
    matters_digest_at: str = "07:30"  # PA decision 6, local time; sent only when non-empty
    matters_tz: str = ""  # IANA zone for dates and the digest; "" = the machine's zone
    # task 0054's engine daily caps (engine_budget_runs / engine_budget_usd, HARBOR_ENGINE_BUDGET_*)
    # were removed by task 0143b: no caps on agent work.
    # ---- task 0136 (WP7): usage page and API budget guard (chat experience design 7) ----------
    usage_host: str = "127.0.0.1"  # never another address: tailscale serve is the only way in
    usage_port: int = 8750
    usage_alert_s: float = 60.0  # budget check / Pushover round
    # Budget Pushover: the Claude app's keys (KEY=VALUE, 0600; None: <home>/config/pushover-claude.env),
    # falling back to selfheal's "Mac Mini" app file (pushover_env) so an alert is never lost.
    usage_pushover_env: Path | None = None

    @property
    def allowed_sources(self) -> tuple[str, ...]:
        """Source networks admitted to the worker API: loopback, home LAN, tailnet."""
        return LOOPBACK_SUBNETS + self.lan_subnets + self.tailnet_subnets

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent.sqlite"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def secrets_path(self) -> Path:
        return self.home / "config" / "secrets.env"

    # ---- WP1 runtime (2026-10-26) ----
    @property
    def outbox_dir(self) -> Path:
        return self.backup_outbox or self.home / "backups" / "outbox"

    @property
    def merge_ssh_key(self) -> Path:
        return self.harbor_merge_ssh_key or self.home / "config" / "coordinator-merge"

    @property
    def merge_known_hosts(self) -> Path:
        return self.harbor_merge_known_hosts or self.home / "config" / "known_hosts"

    @property
    def incident_spool_dir(self) -> Path:
        return self.incident_spool or self.home / "spool" / "incidents"

    @property
    def usage_pushover_paths(self) -> tuple[Path, ...]:
        return (self.usage_pushover_env or self.home / "config" / "pushover-claude.env", self.pushover_env)

    @property
    def maintenance_dir(self) -> Path:
        """task 0040: selfheal maintenance flags (ops/harbor-maintenance; OPERATIONS 10)."""
        return self.home / "run" / "maintenance"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CoordinatorConfig:
        env = os.environ if env is None else env
        kw: dict = {}
        if env.get("HARBOR_HOME"):
            kw["home"] = Path(env["HARBOR_HOME"])
        if env.get("HARBOR_API_PORT"):
            kw["api_port"] = int(env["HARBOR_API_PORT"])
        if env.get("HARBOR_RECONCILE_ATTENTION_S"):
            kw["reconcile_attention_s"] = int(env["HARBOR_RECONCILE_ATTENTION_S"])
        if env.get("HARBOR_HEARTBEAT_TIMEOUT_S"):
            kw["heartbeat_timeout_s"] = int(env["HARBOR_HEARTBEAT_TIMEOUT_S"])
        if env.get("HARBOR_APPROVAL_TTL_S"):
            kw["approval_ttl_s"] = int(env["HARBOR_APPROVAL_TTL_S"])
            if not 60 <= kw["approval_ttl_s"] <= 7 * 86400:
                raise ConfigError("HARBOR_APPROVAL_TTL_S must be between 60 s and 7 days")
        for key, name in (
            ("HARBOR_ROLLOVER_TURNS", "rollover_turns"),
            ("HARBOR_ROLLOVER_TOKENS", "rollover_tokens"),
        ):
            if env.get(key):
                kw[name] = int(env[key])
                if kw[name] < 1:
                    raise ConfigError(f"{key} must be positive")
        if env.get("HARBOR_BACKUP_STAGING"):
            kw["backup_staging"] = Path(env["HARBOR_BACKUP_STAGING"])
        if env.get("HARBOR_ALL_AGENTS_PLAN"):
            kw["all_agents_planning"] = env["HARBOR_ALL_AGENTS_PLAN"].strip() == "1"
        if env.get("HARBOR_BIND_HOSTS"):
            kw["bind_hosts"] = tuple(h.strip() for h in env["HARBOR_BIND_HOSTS"].split(",") if h.strip())
        # ---- WP1 runtime (2026-10-26) ----
        if env.get("HARBOR_BACKUP_OUTBOX"):
            kw["backup_outbox"] = Path(env["HARBOR_BACKUP_OUTBOX"])
        if env.get("HARBOR_HOMEDATA_TIMEOUT_S"):
            kw["homedata_timeout_s"] = float(env["HARBOR_HOMEDATA_TIMEOUT_S"])
            if not 0.1 <= kw["homedata_timeout_s"] <= 60:
                raise ConfigError("HARBOR_HOMEDATA_TIMEOUT_S must be between 0.1 and 60 s")
        if env.get("HARBOR_MERGE_VIA"):
            kw["harbor_merge_via"] = env["HARBOR_MERGE_VIA"].strip()
            if kw["harbor_merge_via"] not in MERGE_TRANSPORTS:
                raise ConfigError(f"HARBOR_MERGE_VIA must be one of {', '.join(MERGE_TRANSPORTS)}")
        if env.get("HARBOR_MERGE_SSH_TARGET"):
            kw["harbor_merge_ssh_target"] = env["HARBOR_MERGE_SSH_TARGET"].strip()
        if env.get("HARBOR_MERGE_SSH_KEY"):
            kw["harbor_merge_ssh_key"] = Path(env["HARBOR_MERGE_SSH_KEY"])
        if env.get("HARBOR_MERGE_BIN"):
            kw["harbor_merge_bin"] = Path(env["HARBOR_MERGE_BIN"])
        for host in kw.get("bind_hosts", ()):
            if host in ("::", ""):  # IPv6 wildcard: the allowlist is IPv4 only
                raise ConfigError(f"unsupported bind host {host!r}")
        # WP4 allowlist (loopback is always admitted)
        if env.get("HARBOR_LAN_SUBNETS"):
            kw["lan_subnets"] = parse_subnets(env["HARBOR_LAN_SUBNETS"])
        if env.get("HARBOR_TAILNET_SUBNETS"):
            kw["tailnet_subnets"] = parse_subnets(env["HARBOR_TAILNET_SUBNETS"])
        if env.get("HARBOR_PROJECTS_ROOT"):
            kw["projects_root"] = Path(env["HARBOR_PROJECTS_ROOT"])
        if env.get("HARBOR_PROJECTS_LIST_TIMEOUT_S"):
            kw["projects_list_timeout_s"] = float(env["HARBOR_PROJECTS_LIST_TIMEOUT_S"])
        if env.get("HARBOR_LOCAL_PROJECTS_ROOTS"):  # task 0064: colon-separated absolute paths
            roots = tuple(Path(d) for d in env["HARBOR_LOCAL_PROJECTS_ROOTS"].split(":") if d)
            if any(not r.is_absolute() for r in roots):
                raise ConfigError("HARBOR_LOCAL_PROJECTS_ROOTS entries must be absolute paths")
            kw["local_projects_roots"] = roots
        # task 0015: incidents
        for key, name in (
            ("HARBOR_INCIDENT_SPOOL", "incident_spool"),
            ("HARBOR_SELFHEAL_DIR", "selfheal_dir"),
            ("HARBOR_PUSHOVER_ENV", "pushover_env"),
            ("HARBOR_USAGE_PUSHOVER_ENV", "usage_pushover_env"),  # task 0136
        ):
            if env.get(key):
                kw[name] = Path(env[key])
        return cls(**kw)
