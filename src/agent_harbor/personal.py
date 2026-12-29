"""Everything that belongs to one person or one home, read from a single settings file.

Order: $HARBOR_CONFIG, then ~/agent-harbor/config/harbor.toml (the Mac mini), then
~/agent-system/config/harbor.toml (the MacBook). With none of them the packaged example is loaded, so
the tests and `--help` work on a fresh clone, but `require_ready()` stops the coordinator and the
workers: the example Telegram ID must never be the account that a running bot obeys.

Files outside this package (LaunchAgents, shell scripts, the Swift helper) cannot import this module.
`scripts/configure.py` writes the same values into them at install time.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

DEFAULT_PATHS = ("~/agent-harbor/config/harbor.toml", "~/agent-system/config/harbor.toml")
# (section, key) of the values that must differ from the example before anything may start
REQUIRED = (
    ("owner", "telegram_user_id"),
    ("owner", "display_name"),
    ("mail", "personal"),
    ("mail", "icloud"),
    ("mac_mini", "user"),
    ("mac_mini", "lan_host"),
    ("mac_mini", "tailscale_ip"),
    ("mac_mini", "tailnet_host"),
    ("mac_mini", "volume_uuid"),
    ("macbook", "user"),
    ("github", "user"),
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_USER = re.compile(r"[a-z_][a-z0-9_.-]{0,30}")
_HOST = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
_GITHUB = re.compile(r"[A-Za-z0-9-]{1,39}")
_NAME = re.compile(r"[A-Za-z\u00c0-\u024f.' -]{1,80}")


class SettingsError(RuntimeError):
    """The settings file is missing, malformed or still the example."""


@dataclass(frozen=True)
class Settings:
    source: Path | None  # None: the packaged example
    telegram_user_id: int
    display_name: str
    timezone: str
    mail_personal: str
    mail_icloud: str
    mail_work: str  # "" when there is no second account
    mini_user: str
    lan_host: str
    lan_subnets: tuple[str, ...]
    tailscale_name: str
    tailscale_ip: str
    tailnet_host: str
    volume_uuid: str
    macbook_user: str
    github_user: str
    school_name: str
    school_domain: str
    school_file_hosts: tuple[str, ...]
    school_children: tuple[dict, ...]
    profile: dict[str, list[str]]

    @property
    def mail_addresses(self) -> tuple[str, ...]:
        return tuple(a for a in (self.mail_personal, self.mail_work, self.mail_icloud) if a)

    @property
    def mini_home(self) -> Path:
        return Path("/Users") / self.mini_user


def example_text() -> str:
    return (resources.files("agent_harbor") / "harbor.example.toml").read_text(encoding="utf-8")


def find(env: Mapping[str, str] | None = None) -> Path | None:
    env = os.environ if env is None else env
    if env.get("HARBOR_CONFIG"):
        return Path(env["HARBOR_CONFIG"]).expanduser()  # named explicitly: must exist
    for p in DEFAULT_PATHS:
        path = Path(p).expanduser()
        if path.is_file():
            return path
    return None


def _match(pattern: re.Pattern, value, where: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SettingsError(f"{where} is missing or not valid")
    return value


def parse(text: str, source: Path | None = None) -> Settings:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{source or 'the example settings'}: {e}") from e

    def get(section: str, key: str, default=None):
        part = raw.get(section, {})
        if not isinstance(part, dict):
            raise SettingsError(f"[{section}] must be a section")
        return part.get(key, default)

    uid = get("owner", "telegram_user_id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        raise SettingsError("owner.telegram_user_id must be a positive number")
    subnets = get("mac_mini", "lan_subnets", [])
    if not isinstance(subnets, list) or not subnets:
        raise SettingsError("mac_mini.lan_subnets needs at least one network")
    try:
        nets = [ipaddress.IPv4Network(n, strict=False) for n in subnets]
        ip = str(ipaddress.IPv4Address(get("mac_mini", "tailscale_ip")))
        volume = str(uuid.UUID(get("mac_mini", "volume_uuid"))).upper()
    except (ValueError, TypeError, AttributeError) as e:
        raise SettingsError(f"[mac_mini]: {e}") from e
    if any(n.prefixlen < 16 or not n.is_private for n in nets):
        raise SettingsError("mac_mini.lan_subnets must be private networks no larger than a /16")
    children = []
    for c in get("school", "children", []):
        if not isinstance(c, dict):
            raise SettingsError("school.children entries must be tables")
        missing = [k for k in ("key", "name", "grade", "next_grade", "grade_page") if not c.get(k)]
        if missing:
            raise SettingsError(f"school.children: missing {', '.join(missing)}")
        children.append(dict(c))
    profile = raw.get("profile", {})
    if not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in profile.values()):
        raise SettingsError("[profile] values must be lists of text lines")
    work = get("mail", "work", "")
    return Settings(
        source=source,
        telegram_user_id=uid,
        display_name=_match(_NAME, get("owner", "display_name"), "owner.display_name"),
        timezone=get("owner", "timezone", "America/Denver"),
        mail_personal=_match(_EMAIL, get("mail", "personal"), "mail.personal"),
        mail_icloud=_match(_EMAIL, get("mail", "icloud"), "mail.icloud"),
        mail_work=_match(_EMAIL, work, "mail.work") if work else "",
        mini_user=_match(_USER, get("mac_mini", "user"), "mac_mini.user"),
        lan_host=_match(_HOST, get("mac_mini", "lan_host"), "mac_mini.lan_host"),
        lan_subnets=tuple(str(n) for n in nets),
        tailscale_name=_match(_HOST, get("mac_mini", "tailscale_name"), "mac_mini.tailscale_name"),
        tailscale_ip=ip,
        tailnet_host=_match(_HOST, get("mac_mini", "tailnet_host"), "mac_mini.tailnet_host"),
        volume_uuid=volume,
        macbook_user=_match(_USER, get("macbook", "user"), "macbook.user"),
        github_user=_match(_GITHUB, get("github", "user"), "github.user"),
        school_name=get("school", "name", ""),
        school_domain=get("school", "domain", ""),
        school_file_hosts=tuple(get("school", "file_hosts", [])),
        school_children=tuple(children),
        profile={k: list(v) for k, v in profile.items()},
    )


def load(env: Mapping[str, str] | None = None) -> Settings:
    path = find(env)
    if path is None:
        return parse(example_text())
    try:
        return parse(path.read_text(encoding="utf-8"), path)
    except OSError as e:
        raise SettingsError(f"cannot read {path}: {e.strerror}") from e


def example_values_left(text: str) -> list[str]:
    """REQUIRED values that are still the ones from the example file."""
    mine, example = tomllib.loads(text), tomllib.loads(example_text())
    return [f"{s}.{k}" for s, k in REQUIRED if mine.get(s, {}).get(k) == example[s][k]]


def require_ready(settings: Settings | None = None) -> None:
    """Refuse to run on example values. Called first by the coordinator and by every worker."""
    s = settings or SETTINGS
    if s.source is None:
        raise SettingsError(f"no settings file: copy harbor.example.toml to {DEFAULT_PATHS[0]} and fill it in")
    left = example_values_left(s.source.read_text(encoding="utf-8"))
    if left:
        raise SettingsError(f"{s.source} still has example values: {', '.join(left)}")


SETTINGS = load()
