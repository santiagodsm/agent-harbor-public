"""The coordinator process: one asyncio loop running the Telegram gateway, the outbox, the worker
API (one uvicorn server per bind address) and periodic maintenance.

Runs as unix user `harbor` from the LaunchDaemon com.agentharbor.coordinator. Its PATH does not
even contain Claude Code: model work only ever happens inside a worker (CLAUDE.md Rule 1). The
only program it can start is the merge gate, /Users/harbor/bin/harbor-merge, through
agent_harbor.merge_gate (Phase 3 pipeline, run in a thread so the event loop never blocks).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import logging.handlers
import os
import signal
import socket

import uvicorn
from telegram import Bot
from telegram.request import HTTPXRequest

from agent_harbor import personal
from agent_harbor.config import CoordinatorConfig, coordinator_secrets, read_secrets_env
from agent_harbor.coordinator.api import create_app
from agent_harbor.coordinator.files_handoff import FilesSettings
from agent_harbor.coordinator.service import Coordinator
from agent_harbor.db.repository import Database
from agent_harbor.engine.scheduler import Engine, engine_loop
from agent_harbor.engine.store import EngineStore
from agent_harbor.gateway import matters_topic
from agent_harbor.gateway.telegram_gateway import TelegramGateway
from agent_harbor.merge_gate import HarborMergeClient
from agent_harbor.netpolicy import SourceAllowlist
from agent_harbor.redact import DEFAULT_FORMAT, RedactingFormatter

log = logging.getLogger("agent_harbor.coordinator")


def seed_profile(db, cfg) -> int | None:
    """Task 0070 (OPERATIONS 35.6): at the first start with migration 0026, write the owner's
    profile from his own written instructions (approved by default, recorded as such). Later
    starts do nothing. A failure is logged, never a start failure (sessions then get no profile)."""
    from agent_harbor import profile_seed
    from agent_harbor.profile import ProfileStore

    try:
        vid = ProfileStore(db).ensure_seed(
            profile_seed.PERSON, int(cfg.authorized_user_id), profile_seed.SEED, profile_seed.SOURCES
        )
    except Exception:  # noqa: BLE001
        log.exception("profile seed failed; sessions run without a profile")
        return None
    if vid is not None:
        log.info("profile seeded for %s: version %s", profile_seed.PERSON, vid)
    return vid


def setup_logging(cfg: CoordinatorConfig, secrets: list[str]) -> None:
    cfg.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = RedactingFormatter(secrets, DEFAULT_FORMAT)  # redacts messages AND tracebacks
    file_h = logging.handlers.RotatingFileHandler(
        cfg.logs_dir / "coordinator.log", maxBytes=5_000_000, backupCount=5
    )
    stream_h = logging.StreamHandler()
    for h in (file_h, stream_h):
        h.setFormatter(fmt)
        root.addHandler(h)
    # httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
    for noisy in ("httpx", "httpcore", "telegram", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class _Server(uvicorn.Server):
    """uvicorn server that leaves signal handling to us (several servers share one loop)."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _bind(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(False)
    return sock


async def serve_api(app, host: str, port: int, stop: asyncio.Event) -> None:
    """Serve on host:port; if the address cannot be bound yet, retry every 30 s. With the default
    0.0.0.0 (WP4) the socket also covers interfaces that come up later (Tailscale at boot)."""
    while not stop.is_set():
        try:
            sock = _bind(host, port)
        except OSError as e:
            log.warning("cannot bind %s:%d (%s); retrying in 30s", host, port, e.strerror)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 30)
            continue
        server = _Server(
            # proxy_headers off: the source allowlist must see the real TCP peer, never a header
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_config=None,
                access_log=False,
                lifespan="off",
                proxy_headers=False,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        log.info("worker API listening on %s:%d", host, port)
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        server.should_exit = True
        await task
        stopper.cancel()
        if not stop.is_set():
            log.error("API server on %s:%d exited; restarting in 5s", host, port)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 5)


async def maintenance_loop(service: Coordinator, stop: asyncio.Event, interval: float = 15.0) -> None:
    while not stop.is_set():
        try:
            service.maintenance()
        except Exception:  # noqa: BLE001
            log.exception("maintenance failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)


async def pipeline_loop(service: Coordinator, stop: asyncio.Event, interval: float = 10.0) -> None:
    """Phase 3: open changes, assign reviews, record evidence, merge or ask for approval."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(service.advance_pipeline)
        except Exception:  # noqa: BLE001
            log.exception("review pipeline round failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)


async def usage_alert_loop(db, cfg: CoordinatorConfig, stop: asyncio.Event) -> None:
    """Task 0136 (WP7): the API budget's 80 % / 100 % Pushover (blocking HTTPS: in a thread)."""
    from agent_harbor.usage import budget as usage_budget

    while not stop.is_set():
        try:
            await asyncio.to_thread(usage_budget.check_alerts, db, cfg.usage_pushover_paths)
        except Exception:  # noqa: BLE001
            log.exception("usage budget check failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), cfg.usage_alert_s)


async def run(cfg: CoordinatorConfig) -> None:
    from agent_harbor import role_seam

    role_seam.mark_coordinator()  # Rule 1: worker-only seams refuse from here on (0117 I2 fix h)
    secrets = coordinator_secrets(read_secrets_env(cfg.secrets_path))
    setup_logging(cfg, secrets.redaction_values())
    os.umask(0o077)
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.incident_spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)  # selfheal writes here
    db = Database(cfg.db_path)
    applied = db.migrate()
    log.info(
        "coordinator starting; db %s (migrations applied now: %s); workers with tokens: %s",
        cfg.db_path,
        applied or "none",
        sorted(set(secrets.worker_tokens.values())),
    )
    db.audit("coordinator", "coordinator.start", "ok", metadata={"migrations": applied})
    # review round 1 (finding 3): the awareness switch file exists before the first tick, with the
    # features that reach outside off until the owner turns them on (never overwritten)
    from agent_harbor.awareness import switches as aw_switches

    aw_switches.ensure_file()
    merge = None
    # WP1: harbor-merge lives in harbor's home, which miniowner cannot list; with the ssh/sudo
    # transports the check is on our side of the door (the key), harbor-merge checks the rest.
    if cfg.harbor_merge_via == "ssh":
        ready, what = cfg.merge_ssh_key.is_file(), cfg.merge_ssh_key
    elif cfg.harbor_merge_via == "sudo":
        ready, what = True, cfg.harbor_merge_bin
    else:
        ready, what = cfg.harbor_merge_bin.is_file(), cfg.harbor_merge_bin
    if ready:
        merge = HarborMergeClient.from_config(cfg)
        log.info("merge gate via %s", cfg.harbor_merge_via)
    else:
        log.warning("%s missing: review/merge pipeline paused (nothing merges)", what)
    service = Coordinator(db, cfg, merge=merge)
    seed_profile(db, cfg)  # task 0070: the owner's first profile version, once
    allowlist = SourceAllowlist(cfg.allowed_sources)
    # task 0040: engine scheduler (dark: no jobs exist yet). Other job kinds get their handlers
    # in later packages. task 0047: reminders go to the Matters topic (Alerts until it exists).
    service.engine = Engine(
        EngineStore(db),
        cfg.maintenance_dir,
        deliver_reminder=lambda r, text: matters_topic.deliver_reminder(service, r, text),
        # task 0049 (W15): mail watchers; task 0054 (W20): web watchers and web `run` jobs (the
        # watch handler sends mail jobs on to the email path)
        handlers={"watch": service.web.watch_handler, "run": service.web.run_handler},
    )
    app = create_app(
        service,
        secrets.worker_tokens,
        allowlist=allowlist,
        bot_tokens={"personal": secrets.telegram_token},  # task 0111: initData HMAC; never leaves here
    )
    log.info("worker API binds %s; admits sources %s", ",".join(cfg.bind_hosts), allowlist)
    bot = Bot(
        secrets.telegram_token,
        get_updates_request=HTTPXRequest(read_timeout=cfg.poll_timeout_s + 10, connection_pool_size=1),
    )
    gateway = TelegramGateway(bot, service, cfg.authorized_user_id, cfg.poll_timeout_s)
    # W10: the personal bot as a harbor-files caller (token from secrets.env; none = API off,
    # uploads still go to the spool and are processed when the service runs)
    gateway.files.configure(FilesSettings.from_env(cfg.home, secrets.files_token))
    # task 0111 (browser 7.5): the quiet [Watch] card, sent and edited by the coordinator
    from agent_harbor.gateway.browser_cards import BrowserCards

    browser_cards = BrowserCards(gateway)
    app.state.browser_cards = browser_cards
    from agent_harbor.usage import page as usage_page

    usage_app = usage_page.create_app(db, expected=usage_page.expected_login())  # task 0136
    released = gateway.reset_outbox_claims()
    if released:
        log.info("released %d outbound claims left by the previous process", released)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with bot:
        me = await bot.get_me()
        log.info("telegram bot @%s ready", me.username)
        await gateway.register_commands()  # the '/' menu, from code (task 0021); best effort
        tasks = [
            asyncio.create_task(gateway.poll_loop(stop)),
            asyncio.create_task(gateway.outbox_loop(stop)),
            asyncio.create_task(gateway.drafts.loop(stop)),  # task 0134 (WP5): drafts / edit fallback
            asyncio.create_task(maintenance_loop(service, stop)),
            asyncio.create_task(pipeline_loop(service, stop)),
            asyncio.create_task(gateway.incidents.loop(stop)),  # task 0015: selfheal spool -> Telegram
            asyncio.create_task(gateway.files.loop(stop)),  # W10: harbor-files events -> file cards
            asyncio.create_task(engine_loop(service.engine, stop, cfg.engine_tick_s)),  # task 0040
            asyncio.create_task(gateway.matters.loop(stop)),  # task 0047: cards, wakes, 07:30 digest
            asyncio.create_task(gateway.rules.loop(stop)),  # W22: rules spool, Sunday weekly review
            asyncio.create_task(browser_cards.loop(stop)),  # task 0111: [Watch] cards edited to closed
            *[asyncio.create_task(serve_api(app, h, cfg.api_port, stop)) for h in cfg.bind_hosts],
            # task 0136 (WP7): the usage page, loopback only (switch `usage_page` checked per request)
            asyncio.create_task(serve_api(usage_app, cfg.usage_host, cfg.usage_port, stop)),
            asyncio.create_task(usage_alert_loop(db, cfg, stop)),
        ]
        done, _ = await asyncio.wait(
            {*tasks, asyncio.create_task(stop.wait())}, return_when=asyncio.FIRST_COMPLETED
        )
        crashed = [t.exception() for t in done if not stop.is_set() and t.exception() is not None]
        for exc in crashed:
            log.error("component crashed: %r", exc)
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await gateway.stop_all_typing()  # also done by outbox_loop; idempotent
    db.audit("coordinator", "coordinator.stop", "crashed" if crashed else "ok")
    db.close()
    log.info("coordinator stopped")
    if crashed:
        raise SystemExit(1)  # launchd KeepAlive restarts us


def main() -> int:
    personal.require_ready()  # never run with the example Telegram ID or addresses
    asyncio.run(run(CoordinatorConfig.from_env()))
    return 0
