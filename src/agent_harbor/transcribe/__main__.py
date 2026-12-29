"""`python -m agent_harbor.transcribe <serve|transcribe|check|fetch-model>`.

serve        run the service (LaunchAgent com.agentharbor.transcribe, 127.0.0.1:8746)
transcribe   CLI client: `transcribe <audio> <out_dir>` submits to the running service (one queue
             for every caller), waits, prints the transcript path; exit 1 with the reason on failure
check        preflight: mlx-whisper, ffmpeg, model cache, token, job table (never downloads)
fetch-model  deploy only: download the model into this service's own cache (internal disk)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from agent_harbor.transcribe.settings import DEFAULT_MODEL, MODELS, TranscribeConfig


def build_service(cfg: TranscribeConfig):
    from agent_harbor.transcribe.engine import ChildEngine
    from agent_harbor.transcribe.fileio import Storage
    from agent_harbor.transcribe.guards import Guards
    from agent_harbor.transcribe.service import TranscribeService
    from agent_harbor.transcribe.store import JobStore
    from agent_harbor.transcribe.warm import WarmKeeper

    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return TranscribeService(
        cfg, JobStore(cfg.db_path), Storage(cfg), Guards(cfg), ChildEngine(cfg), warm=WarmKeeper(cfg)
    )


def serve(cfg: TranscribeConfig) -> int:
    import uvicorn

    from agent_harbor.transcribe.api import create_app, ensure_token

    svc = build_service(cfg)
    reasons = svc.not_ready()
    if reasons:  # stays up and says so in /v1/health; never crash-loops on a missing extra or model
        logging.getLogger("agent_harbor.transcribe").warning("starting NOT READY: %s", "; ".join(reasons))
    svc.start()
    app = create_app(svc, ensure_token(cfg.token_path))
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=cfg.port, proxy_headers=False, log_level="warning", access_log=False
        )
    )
    try:
        server.run()  # returns on SIGTERM (launchd bootout)
    finally:
        svc.stop()
        svc.store.close()
    return 0


def client(cfg: TranscribeConfig, args) -> int:
    import httpx

    from agent_harbor.transcribe.api import read_token

    tok = read_token(cfg.token_path)
    if not tok:
        print(f"no token at {cfg.token_path}: is transcribe-svc installed and started?", file=sys.stderr)
        return 2
    base = f"http://127.0.0.1:{cfg.port}"
    h = {"Authorization": f"Bearer {tok}"}
    body = {
        "audio": str(Path(args.audio).absolute()),
        "out_dir": str(Path(args.out_dir).absolute()),
        "language": args.language,
        "model": args.model,
        "job_id": args.job_id,
    }
    try:
        with httpx.Client(timeout=10.0) as c:
            r = c.post(f"{base}/v1/jobs", json={k: v for k, v in body.items() if v is not None}, headers=h)
            if r.status_code != 202:
                print(f"refused ({r.status_code}): {r.text[:300]}", file=sys.stderr)
                return 1
            jid = r.json()["id"]
            if args.no_wait:
                print(jid)
                return 0
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                job = c.get(f"{base}/v1/jobs/{jid}", headers=h).json()
                if job["status"] == "done":
                    print((job.get("outputs") or {}).get("json", ""))
                    return 0
                if job["status"] == "failed":
                    print(f"failed: {job.get('reason')}", file=sys.stderr)
                    return 1
                time.sleep(2.0)
    except httpx.HTTPError as e:
        print(f"transcribe-svc not reachable on {base}: {e}", file=sys.stderr)
        return 2
    print(f"job {jid} still not finished after {args.timeout:.0f} s (it keeps running)", file=sys.stderr)
    return 3


def check(cfg: TranscribeConfig) -> int:
    from agent_harbor.transcribe.audio import find_tool
    from agent_harbor.transcribe.engine import mlx_available, model_path
    from agent_harbor.transcribe.store import JobStore

    bad = 0

    def line(ok: bool, msg: str, warn: bool = False) -> None:
        nonlocal bad
        print(f"{'PASS' if ok else ('WARN' if warn else 'FAIL')}  {msg}")
        bad += 0 if ok or warn else 1

    ok, why = mlx_available()
    line(ok, f"mlx-whisper importable ({why})")
    for t in ("ffmpeg", "ffprobe"):
        p = find_tool(t)
        line(bool(p), f"{t}: {p or 'not found'}")
    mp = model_path(cfg, cfg.default_model)
    line(
        mp is not None,
        f"model {cfg.default_model}: {mp or 'not in ' + str(cfg.model_cache) + ' (run fetch-model)'}",
    )
    line(cfg.token_path.is_file(), f"token {cfg.token_path} (created by the first start)", warn=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    s = JobStore(cfg.db_path)
    line(True, f"job table {cfg.db_path}: {s.counts() or 'empty'}")
    s.close()
    return 1 if bad else 0


def status(cfg: TranscribeConfig) -> int:
    """Task 0137 (WP8): the Whisper active-hours rule, its guard values and a live reading (read
    only: two sysctl reads and the two neighbour GETs), plus the service's own view if it runs."""
    import httpx

    from agent_harbor.transcribe.warm import WarmKeeper

    w = WarmKeeper(cfg)
    st = w.status()
    print(f"whisper_active_hours: {'on' if st['switch'] else 'off'}; rule {st['rule']}")
    print(f"active now: {st['active_now']}; idle limit now {st['idle_limit_s']:.0f} s")
    g = st["guards"]
    print(
        f"guards (every {g['every_s']:.0f} s while loaded): pressure {g['pressure']}, free >= "
        f"{g['free_min_mb']:.0f} MB, swap <= {g['swap_max_mb']:.0f} MB, Ollama {g['ollama']}, "
        f"MediaApp {g['mediaapp']}"
    )
    why = w.unload_reason()
    print(f"reading now: {'keep allowed' if why is None else 'would unload: ' + why}")
    first = st["first_rss_mb"]
    print(f"first measured Whisper RSS: {f'{first} MB' if first else 'not measured yet'}")
    try:
        h = httpx.get(f"http://127.0.0.1:{cfg.port}/v1/health", timeout=3.0).json()
        print(f"service: model_loaded={h.get('model_loaded')} state={h.get('state')} warm={h.get('warm')}")
    except (httpx.HTTPError, ValueError) as e:
        print(f"service not reachable on {cfg.port}: {type(e).__name__}")
    return 0


def fetch_model(cfg: TranscribeConfig, name: str) -> int:
    """Deploy step (OPERATIONS 22): the only code that downloads anything. Run by hand, once."""
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print(
            "huggingface_hub missing: this is not the transcribe venv (install the 'transcribe' extra)",
            file=sys.stderr,
        )
        return 2
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
    cfg.model_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = snapshot_download(
        repo_id=MODELS[name],
        cache_dir=str(cfg.model_cache),
        allow_patterns=["config.json", "weights.safetensors", "weights.npz", "*.json"],
    )
    print(f"model {name} ({MODELS[name]}) in {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="python -m agent_harbor.transcribe")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("check")
    sub.add_parser("status")  # task 0137 (WP8)
    t = sub.add_parser("transcribe")
    t.add_argument("audio")
    t.add_argument("out_dir")
    t.add_argument("--language")
    t.add_argument("--model", choices=sorted(MODELS))
    t.add_argument("--job-id")
    t.add_argument("--timeout", type=float, default=4 * 3600.0, help="seconds to wait for the result")
    t.add_argument("--no-wait", action="store_true", help="print the job id and return")
    f = sub.add_parser("fetch-model")
    f.add_argument("--model", choices=sorted(MODELS), default=DEFAULT_MODEL)
    args = ap.parse_args(argv)
    cfg = TranscribeConfig.from_env()
    if args.cmd == "serve":
        return serve(cfg)
    if args.cmd == "transcribe":
        return client(cfg, args)
    if args.cmd == "check":
        return check(cfg)
    if args.cmd == "status":
        return status(cfg)
    return fetch_model(cfg, args.model)


if __name__ == "__main__":
    sys.exit(main())
