"""`python -m agent_harbor.files <serve|migrate|register-caller|check>`.

serve            run the service (LaunchAgent com.agentharbor.files; not loaded in night 1)
migrate          create/upgrade files.sqlite
register-caller  add or update a caller (token stays in the Keychain; only its item name is stored)
check            preflight: database, callers, encryption readiness, HomeData guard (bounded)
key-check        W18: read the age private key from the Keychain (timeout, no prompt) and prove it
                 decrypts what the configured public key encrypts (in memory, nothing written)
"""

from __future__ import annotations

import argparse
import logging
import sys

from agent_harbor.files import callers
from agent_harbor.files.crypto import Age, CryptoError, CryptoUnavailable, KeyUnavailable
from agent_harbor.files.homedata import DriveUnavailable, HomeData
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.resources import ResourceGate
from agent_harbor.files.rules import AgentDbRules
from agent_harbor.files.settings import FilesConfig
from agent_harbor.files.store import FilesDB


def open_db(cfg: FilesConfig) -> FilesDB:
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = FilesDB(cfg.db_path)
    db.migrate()
    return db


def build_pipeline(cfg: FilesConfig) -> Pipeline:
    db = open_db(cfg)
    hd = HomeData(
        cfg.homedata_mount, cfg.homedata_uuid, timeout_s=cfg.homedata_timeout_s, guard_ttl_s=cfg.guard_ttl_s
    )
    gate = ResourceGate(cfg.home, swap_max_mb=cfg.swap_max_mb, disk_min_free_gb=cfg.disk_min_free_gb)
    # W22: filing rules from the one `rule` table in agent.sqlite (domain 'files'), read-only
    rules = AgentDbRules(cfg.data_dir / "agent.sqlite")
    return Pipeline(cfg=cfg, db=db, homedata=hd, gate=gate, rules=rules)


def serve(cfg: FilesConfig) -> int:
    import uvicorn

    from agent_harbor.files.api import create_app
    from agent_harbor.files.service import FilesService

    for d in (cfg.spool_in, cfg.spool_out, cfg.tmp_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = build_pipeline(cfg)
    svc = FilesService(p)
    svc.start()
    # caller tokens: Keychain first, secrets.env fallback (the installer cannot always write the
    # Keychain copy over ssh; secrets.env is the source of truth, read fresh on change)
    tokens = callers.TokenRegistry(p.db, callers.keychain_then_secrets(cfg.home / "config" / "secrets.env"))
    app = create_app(svc, tokens)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=cfg.port, proxy_headers=False, log_level="warning", access_log=False
        )
    )
    # uvicorn handles SIGTERM/SIGINT (launchd bootout) and returns; the loop thread is a daemon
    try:
        server.run()
    finally:
        svc.stop()
        p.db.close()
    return 0


def key_check(cfg: FilesConfig) -> int:
    """Encrypt a few random bytes to the configured recipients, decrypt them with the Keychain key
    in a 0700 temp dir on the internal disk, compare. Prints PASS/FAIL, never the key."""
    import os
    import tempfile
    from pathlib import Path

    age = Age.from_config(cfg)
    probe = os.urandom(32)
    try:
        key = age.identity()
        cipher = age.encrypt_bytes(probe)
        (cfg.home / "staging").mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=cfg.home / "staging") as d:
            c, out = Path(d) / "c", Path(d) / "out"
            c.write_bytes(cipher)
            age.decrypt_file(c, out, len(cipher), key=key)
            ok = out.read_bytes() == probe
    except (CryptoUnavailable, KeyUnavailable, CryptoError, OSError) as e:
        print(f"FAIL  age key: {e}")
        return 1
    msg = "PASS  age key: the Keychain key decrypts what the public key encrypts"
    print(msg if ok else "FAIL  age key: the Keychain key does not match the public key")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="python -m agent_harbor.files")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("migrate")
    sub.add_parser("check")
    sub.add_parser("key-check")
    rc = sub.add_parser("register-caller")
    rc.add_argument("--name", required=True)
    rc.add_argument(
        "--token-keychain", required=True, help="Keychain item (service) name of the caller's token"
    )
    rc.add_argument("--scopes", required=True, help="comma-separated scope patterns, e.g. personal,project:*")
    rc.add_argument("--default-scope", required=True)
    rc.add_argument("--disable", action="store_true")
    args = ap.parse_args(argv)
    cfg = FilesConfig.from_env()

    if args.cmd == "serve":
        return serve(cfg)
    if args.cmd == "key-check":
        return key_check(cfg)
    db = open_db(cfg)
    try:
        if args.cmd == "migrate":
            print(f"files.sqlite schema version {db.schema_version()} at {cfg.db_path}")
            return 0
        if args.cmd == "register-caller":
            c = callers.register(
                db,
                args.name,
                args.token_keychain,
                [s for s in args.scopes.split(",") if s],
                args.default_scope,
                enabled=not args.disable,
            )
            print(
                f"caller {c.name}: scopes {', '.join(c.allowed_scopes)}, default {c.default_scope}, "
                f"{'enabled' if c.enabled else 'disabled'}"
            )
            return 0
        # check
        print(f"PASS  files.sqlite schema {db.schema_version()} ({cfg.db_path})")
        names = [c.name for c in callers.enabled_callers(db)]
        print(f"{'PASS' if names else 'WARN'}  callers: {', '.join(names) or 'none registered'}")
        why = Age.from_config(cfg).status()
        state = "PASS" if why is None else "WARN"
        print(f"{state}  encryption: {why or 'age and the public key are set up'}")
        hd = HomeData(cfg.homedata_mount, cfg.homedata_uuid, timeout_s=cfg.homedata_timeout_s)
        try:
            hd.check()
            print(f"PASS  HomeData {cfg.homedata_mount} has the expected volume UUID")
        except DriveUnavailable as e:
            print(f"FAIL  HomeData: {e}")
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
