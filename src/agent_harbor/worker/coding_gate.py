"""Coding start check (review 2026-10-27, deploy ordering).

While the temporary sudoers rule exists (miniowner may `sudo -n -u harbor`), any process
of the mini's worker user, including a Claude session writing code, can act as harbor and bypass
harbor-merge (write main, the evidence database, the gateway programs). So a worker never runs dev
or review tasks while `sudo -n -u harbor true` succeeds for its user: at start it checks once and,
if the rule is there, forces both off and says so loudly (the heartbeat reports harbor_sudo, which
/status full shows). scripts/install-mini.sh refuses `--enable-dev` for the same reason.

Exception (task 0034, for a setup phase; not recommended): with
HARBOR_ACCEPT_HARBOR_SUDO=1 in the worker's environment (written only by
`install-mini.sh --enable-dev --accept-harbor-sudo`) dev and review stay on while the rule exists;
the worker logs a WARNING at start and reports harbor_sudo "accepted", which /status full shows as
"open, accepted". Without the switch the refusal above is unchanged. The switch counts only
while the installer's marker file `~/agent-harbor/config/coding-accept-harbor-sudo` exists at
start too (review fix 7): the environment variable alone (a plist edited by hand) is refused.

On the MacBook there is no harbor user; sudo fails and nothing changes.
"""

from __future__ import annotations

import dataclasses
import logging
import subprocess
from collections.abc import Callable

from agent_harbor.worker.settings import WorkerConfig

log = logging.getLogger("agent_harbor.worker.coding_gate")

SUDO = "/usr/bin/sudo"
TRUE = "/usr/bin/true"


def harbor_sudo_open(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    """True when this user can run a command as harbor without a password (-n: never prompts)."""
    try:
        r = run([SUDO, "-n", "-u", "harbor", TRUE], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _marker_present(path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def apply(cfg: WorkerConfig, check: Callable[[], bool] = harbor_sudo_open) -> WorkerConfig:
    """The config to run with: dev/review forced off while the harbor sudo rule is open."""
    if not (cfg.dev_enabled or cfg.review_enabled):
        return cfg
    if not check():
        return dataclasses.replace(cfg, harbor_sudo_open=False)
    if cfg.harbor_sudo_accepted and not _marker_present(cfg.harbor_sudo_accept_marker):
        log.error(
            "HARBOR_ACCEPT_HARBOR_SUDO=1 but the accept marker %s is missing: not accepted "
            "(only `install-mini.sh --enable-dev --accept-harbor-sudo` sets both)",
            cfg.harbor_sudo_accept_marker,
        )
        cfg = dataclasses.replace(cfg, harbor_sudo_accepted=False)
    if cfg.harbor_sudo_accepted:
        log.warning(
            "coding ON with `sudo -n -u harbor` working for this user (temporary sudoers rule still "
            "present), accepted by HARBOR_ACCEPT_HARBOR_SUDO=1: a coding session "
            "can act as harbor and bypass harbor-merge. Remove it: sudo rm /etc/sudoers.d/agent-harbor-temp"
        )
        return dataclasses.replace(cfg, harbor_sudo_open=True)
    log.error(
        "coding OFF: `sudo -n -u harbor` works for this user (temporary sudoers rule still present); "
        "dev and review tasks are disabled until it is removed: sudo rm /etc/sudoers.d/agent-harbor-temp"
    )
    return dataclasses.replace(cfg, dev_enabled=False, review_enabled=False, harbor_sudo_open=True)
