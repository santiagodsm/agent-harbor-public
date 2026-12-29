"""The transcribe-svc worker: one thread, one job at a time, FIFO.

Per job: skip if `<stem>.done` already exists (idempotent resume) -> wait for the guards ->
stage the audio on the internal disk -> ffprobe (length limit) -> ffmpeg decode -> MLX child with
a wall-clock limit -> outputs + `.done` marker. Any failure writes `<stem>.error.json` (best
effort: if HomeData itself is the problem the reason stays in the job table) and the next job runs.
The staging dir of a job is always removed. Between jobs the MLX child is stopped after 10 idle
minutes. Health never blocks: it reads only memory and the internal disk.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from agent_harbor.transcribe import audio as audio_mod
from agent_harbor.transcribe.engine import (
    DECODE_OPTIONS,
    ChildEngine,
    EngineError,
    job_timeout,
    mlx_available,
    model_path,
)
from agent_harbor.transcribe.fileio import DriveUnavailable, PathRefused, Storage, marker_paths
from agent_harbor.transcribe.guards import Guards, GuardTimeout
from agent_harbor.transcribe.settings import MODELS, SERVICE_NAME, TranscribeConfig
from agent_harbor.transcribe.store import JobStore

log = logging.getLogger("agent_harbor.transcribe.service")

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
LANG_RE = re.compile(r"^[a-z]{2,3}$")


class SubmitError(ValueError):
    status = 422


class NotReady(SubmitError):
    status = 503


class QueueFull(SubmitError):
    status = 429


def safe_stem(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or "audio"
    return s[:120]


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


class TranscribeService:
    def __init__(
        self,
        cfg: TranscribeConfig,
        store: JobStore,
        storage: Storage,
        guards: Guards,
        engine: ChildEngine,
        *,
        decode=audio_mod.decode_f32,
        probe=audio_mod.probe_duration,
        find_tool=audio_mod.find_tool,
        warm=None,
    ):
        self.cfg, self.store, self.storage, self.guards, self.engine = cfg, store, storage, guards, engine
        self.warm = warm  # task 0137 (WP8): transcribe.warm.WarmKeeper (active hours + guards) or None
        self.decode, self.probe, self.find_tool = decode, probe, find_tool
        self.current: str | None = None
        self.state = "idle"  # idle | waiting | running
        self.waiting_for: str | None = None
        self.last_peak_mb: int | None = None
        self.last_tick: float | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_prune = 0.0

    # ---- readiness and submit ----------------------------------------------------------------

    def not_ready(self) -> list[str]:
        """Reasons the service cannot run jobs now (empty = ready). Never blocks."""
        out = []
        ok, why = mlx_available()
        if not ok:
            out.append(why)
        for tool in ("ffmpeg", "ffprobe"):
            if not self.find_tool(tool):
                out.append(f"{tool} not found")
        if model_path(self.cfg, self.cfg.default_model) is None:
            out.append(
                f"model {self.cfg.default_model} not in the cache {self.cfg.model_cache} (run fetch-model)"
            )
        return out

    def submit(
        self,
        audio: str,
        out_dir: str,
        language: str | None = None,
        model: str | None = None,
        job_id: str | None = None,
    ) -> tuple[dict, bool]:
        model = model or self.cfg.default_model
        if model not in MODELS:
            raise SubmitError(f"unknown model {model!r} (allowed: {', '.join(MODELS)})")
        if language is not None and not LANG_RE.match(language):
            raise SubmitError("language must be a 2-3 letter code like 'es' or 'en'")
        if job_id is not None and not JOB_ID_RE.match(job_id):
            raise SubmitError("job_id must be 1-80 characters of A-Z a-z 0-9 . _ -")
        try:
            self.storage.root_of(Path(audio))
            self.storage.root_of(Path(out_dir))
        except PathRefused as e:
            raise SubmitError(str(e)) from e
        if job_id is not None and (existing := self.store.get(job_id)) is not None:
            return existing, False
        reasons = self.not_ready()
        if reasons:
            raise NotReady("not ready: " + "; ".join(reasons))
        if model != self.cfg.default_model and model_path(self.cfg, model) is None:
            raise NotReady(f"model {model} is not installed")
        if self.store.active_count() >= self.cfg.max_queue:
            raise QueueFull(f"queue is full ({self.cfg.max_queue} jobs)")
        job, created = self.store.add(
            job_id or uuid.uuid4().hex, audio, out_dir, safe_stem(audio), language, model
        )
        self._wake.set()
        return job, created

    # ---- one job -----------------------------------------------------------------------------

    def _fail(self, job: dict, reason: str, attempts: int | None = None) -> None:
        log.warning("job %s failed: %s", job["id"], reason)
        err = {
            "job_id": job["id"],
            "status": "failed",
            "reason": reason,
            "audio": job["audio"],
            "service": SERVICE_NAME,
            "finished_at": time.time(),
        }
        outputs = None
        try:
            outputs = {"error": self.storage.write_error(Path(job["out_dir"]), job["stem"], err)}
        except (DriveUnavailable, PathRefused, OSError) as e:
            reason = f"{reason}; error file not written ({e})"
        fields = {"reason": reason[:500], "finished_at": time.time(), "outputs": outputs}
        if attempts is not None:
            fields["attempts"] = attempts
        self.store.set(job["id"], "failed", **fields)

    def process(self, job: dict) -> str:
        """Run one job to done/failed. Returns the final status."""
        jid, out_dir, stem = job["id"], Path(job["out_dir"]), job["stem"]
        self.current = jid
        staging = self.cfg.staging_dir / jid
        try:
            # idempotent: an earlier run (before a crash) may have finished this file
            try:
                self.storage.check_out_dir(out_dir)
                done_marker = marker_paths(out_dir, stem)["done"]
                if self.storage.exists(done_marker):
                    self.store.set(
                        jid,
                        "done",
                        reason="already done (marker existed)",
                        finished_at=time.time(),
                        outputs={k: str(v) for k, v in marker_paths(out_dir, stem).items() if k != "error"},
                    )
                    return "done"
            except (DriveUnavailable, PathRefused, OSError) as e:
                self._fail(job, f"output dir: {e}")
                return "failed"

            self.state = "waiting"
            self.store.set(jid, "waiting")
            try:
                self.guards.wait(on_wait=self._note_wait, stop=self._stop.is_set)
            except GuardTimeout as e:
                if self._stop.is_set():
                    self.store.set(jid, "queued")  # stopping: keep it for the next start
                    return "queued"
                self._fail(job, f"not started: {e}")
                return "failed"
            self.waiting_for = None

            attempts = int(job.get("attempts") or 0) + 1
            self.state = "running"
            self.store.set(jid, "running", attempts=attempts, started_at=time.time())
            t0 = time.monotonic()
            try:
                src = self.storage.stage_in(Path(job["audio"]), staging)
                length = self.probe(src, self.cfg.ffmpeg_timeout_s)
                if length > self.cfg.max_audio_s:
                    raise audio_mod.AudioError(
                        f"audio is {length / 60:.0f} min, over the {self.cfg.max_audio_s / 60:.0f} min limit"
                    )
                raw = staging / "audio.f32"
                decoded_s = self.decode(src, raw, self.cfg.ffmpeg_timeout_s)
                mdir = model_path(self.cfg, job["model"])
                if mdir is None:
                    raise EngineError(f"model {job['model']} is not installed")
                opts = dict(DECODE_OPTIONS)
                if job.get("language"):
                    opts["language"] = job["language"]
                limit = job_timeout(self.cfg, decoded_s)
                ans = self.engine.run(raw, mdir, opts, limit)
                audio_sha = sha256_file(src)
            except (DriveUnavailable, PathRefused, audio_mod.AudioError, EngineError, OSError) as e:
                self._fail(job, str(e) or type(e).__name__, attempts)
                return "failed"

            res = ans["result"]
            peak = ans.get("peak_mb")
            self.last_peak_mb = peak
            if self.warm is not None:  # task 0137 (WP8): measure and log the warm child's RSS
                try:
                    self.warm.after_job(self.engine, peak)
                except Exception:  # noqa: BLE001 - a measurement must never fail a job
                    log.exception("Whisper RSS measurement failed")
            if isinstance(peak, int) and peak >= self.cfg.peak_warn_mb:
                log.warning(
                    "job %s: MLX peak %d MB is over the %d MB target", jid, peak, self.cfg.peak_warn_mb
                )
            transcript = {
                "version": 1,
                "service": SERVICE_NAME,
                "job_id": jid,
                "audio": job["audio"],
                "audio_sha256": audio_sha,
                "language": res.get("language"),
                "duration_s": round(decoded_s, 2),
                "model": job["model"],
                "model_repo": MODELS[job["model"]],
                "segments": res.get("segments", []),
                "timings": {
                    "total_s": round(time.monotonic() - t0, 1),
                    "transcribe_s": ans.get("run_s"),
                    "peak_mb": peak,
                },
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            lines = [s["text"] for s in transcript["segments"] if s.get("text")]
            text = ("\n".join(lines) if lines else res.get("text", "")).strip() + "\n"
            done = {
                "job_id": jid,
                "status": "done",
                "model": job["model"],
                "language": res.get("language"),
                "duration_s": transcript["duration_s"],
                "finished_at": time.time(),
            }
            try:
                outputs = self.storage.write_result(out_dir, stem, transcript, text, done)
            except (DriveUnavailable, PathRefused, OSError) as e:
                self._fail(job, f"writing the outputs: {e}", attempts)
                return "failed"
            self.store.set(
                jid,
                "done",
                finished_at=time.time(),
                audio_s=round(decoded_s, 2),
                peak_mb=peak,
                outputs=outputs,
                reason=None,
            )
            log.info("job %s done: %.0f s of audio in %.0f s", jid, decoded_s, time.monotonic() - t0)
            return "done"
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            self.current, self.state, self.waiting_for = None, "idle", None

    def _note_wait(self, why: str) -> None:
        self.waiting_for = why

    # ---- loop --------------------------------------------------------------------------------

    def tick(self) -> bool:
        """Run the next queued job if any. Returns True if one ran."""
        self.last_tick = time.time()
        job = self.store.next_queued()
        if job is None:
            if self.warm is not None:  # task 0137 (WP8): active hours + memory/Ollama guards
                self.warm.tick(self.engine)
            else:
                self.engine.maybe_unload()
            if time.monotonic() - self._last_prune > 3600:
                self.store.prune(self.cfg.keep_days)
                self._last_prune = time.monotonic()
            return False
        self.process(job)
        return True

    def start(self) -> None:
        for jid in self.store.recover():
            log.warning("job %s failed: interrupted twice", jid)
        shutil.rmtree(self.cfg.staging_dir, ignore_errors=True)  # leftovers of a crash
        self.cfg.staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._thread = threading.Thread(target=self._run, name="transcribe-worker", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                ran = self.tick()
            except Exception:  # noqa: BLE001 - the loop must survive one bad job
                log.exception("transcribe tick failed")
                ran = False
            if not ran:
                self._wake.wait(5.0)
                self._wake.clear()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)
        self.engine.stop()

    def health(self) -> dict:
        reasons = self.not_ready()
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "ready": not reasons,
            "not_ready": reasons,
            "busy": self.state == "running",
            "state": self.state,
            "waiting_for": self.waiting_for,
            "current_job": self.current,
            "queue": self.store.counts(),
            "model": self.cfg.default_model,
            "model_loaded": self.engine.loaded,
            "last_peak_mb": self.last_peak_mb,
            "warm": self.warm.status(self.engine) if self.warm is not None else None,
            "guards": self.guards.last,
            "drive": self.storage.homedata.last_status,
            "last_tick_age_s": None if self.last_tick is None else round(time.time() - self.last_tick, 1),
        }
