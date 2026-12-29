"""The harbor-files loop: one worker thread, one file at a time.

Each tick (every `spool_scan_s`):
  1. resume files left in `filing` (a crash or a drive outage in the middle of filing). Files in
     `received` resume through their hand-off, which stays in the spool until they are landed;
  2. scan every enabled caller's spool directory and process the hand-offs in arrival order;
  3. rebuild the index files of changed scopes, at most every `index_min_interval_s`;
  4. once an hour, prune spool done/ and bad/ older than keep_days.
W18 (task 0052): files held for the encryption key (status `failed` + hold_reason, so older code
never resumes them) are released back to `filing` only when encryption can run (then a `fixed`
incident line); queued /reprocess requests run before the lanes; filed files that
must be encrypted but are stored in clear are encrypted a few per tick; stale crypt work dirs
(plaintext) are removed at start and hourly.
HomeData problems never stop the loop: the item stays queued and the next tick retries; after
a DriveUnavailable the rest of the tick's HomeData work is skipped (the drive is not answering).
The asyncio loop of the API never runs any of this (FP 3.5, CLAUDE.md "HomeData access never blocks").
"""

from __future__ import annotations

import logging
import threading
import time

from agent_harbor.files import autofile, callers, crypto, exit, front, index_files, reprocess, secure, spool
from agent_harbor.files.homedata import DriveUnavailable
from agent_harbor.files.pipeline import Pipeline

log = logging.getLogger("agent_harbor.files.service")


class FilesService:
    def __init__(self, p: Pipeline):
        self.p = p
        self.busy = False
        self.last_tick: float | None = None
        self._last_index = 0.0
        self._last_prune = 0.0
        self._last_stale = -1e9  # task 0141: first tick files stale ones
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # W9: PDF and image lanes + file_enrich exchange (files/lanes/runner.py)
        from agent_harbor.files.lanes.runner import Lanes

        self.lanes = Lanes(p)
        # W17: audio lane + voice notes (files/lanes/audio_runner.py)
        from agent_harbor.files.lanes.audio_runner import AudioLane

        self.audio = AudioLane(p, lanes=self.lanes)

    # ---- one tick ------------------------------------------------------------------------------

    def tick(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        stats = {"processed": 0, "filed": 0, "retry": 0, "bad": 0}
        self.busy = True
        try:
            drive_down = False
            # W18: held files (encryption key missing) are retried only once encryption can run
            # (held = `failed` + hold_reason, never `filing`: review fix wave B, finding 1)
            crypt_ok = self.p.age.status() is None
            if crypt_ok:
                held = secure.release_held(self.p)
                if held:
                    secure.release_note(self.p, held)
            for r in self.p.db.query(
                "SELECT file_id FROM file WHERE status = 'filing' ORDER BY updated_at LIMIT 20"
            ):
                st = exit.file_now(self.p, int(r["file_id"]))
                if st == "filed":
                    stats["filed"] += 1
                elif st == "filing":
                    drive_down = drive_down or self.p.homedata.last_status != "ok"
            for caller in callers.enabled_callers(self.p.db):
                if drive_down:
                    break
                for path in spool.pending(self.p.cfg.spool_in, caller.name):
                    res = front.process_handoff(self.p, path, caller.name)
                    stats["processed"] += 1
                    if res == "retry":
                        stats["retry"] += 1
                        drive_down = True
                        break
                    if res == "bad":
                        stats["bad"] += 1
            if not drive_down:  # W18: queued /reprocess requests, one per tick
                try:
                    stats["reprocessed"] = reprocess.run_pending(self.p, self.lanes)
                except DriveUnavailable:
                    drive_down = True
            if not drive_down:  # W9: lanes for landed PDFs/images, verdicts back, sidecars
                try:
                    stats["lanes"] = self.lanes.tick()
                except DriveUnavailable:
                    drive_down = True
                except Exception:  # noqa: BLE001 - lanes must not stop filing and the index
                    log.exception("lanes tick failed")
            if not drive_down and crypt_ok:  # W18: filed in clear but must be encrypted
                try:
                    stats["encrypted"] = secure.encrypt_backlog(self.p)
                except DriveUnavailable:
                    drive_down = True
                except (OSError, crypto.CryptoError, crypto.CryptoUnavailable) as e:
                    log.warning("encrypting a filed file postponed: %s", e)
            if not drive_down:  # W17: audio lane (transcribe-svc jobs, voice notes)
                try:
                    stats["audio"] = self.audio.tick()
                except DriveUnavailable:
                    drive_down = True
                except Exception:  # noqa: BLE001 - the audio lane must not stop filing either
                    log.exception("audio lane tick failed")
            if not drive_down and now - self._last_stale >= 3600:  # task 0141: files waiting 3+ days
                try:
                    stats["stale_filed"] = len(autofile.file_stale(self.p))
                except DriveUnavailable:
                    drive_down = True
                except Exception:  # noqa: BLE001 - never stops filing and the index
                    log.exception("filing stale files failed")
                self._last_stale = now
            if not drive_down and now - self._last_index >= self.p.cfg.index_min_interval_s:
                self.rebuild_indexes()
                self._last_index = now
            if now - self._last_prune >= 3600:
                spool.prune(self.p.cfg.spool_in, self.p.cfg.keep_days)
                spool.prune(self.p.cfg.spool_out, self.p.cfg.keep_days)
                crypto.prune_stale(self.p.cfg.home)  # W18: plaintext work dirs left by a crash
                self._last_prune = now
        finally:
            self.busy = False
            self.last_tick = time.time()
        return stats

    def rebuild_indexes(self) -> None:
        dirty = self.p.take_dirty()
        for scope in sorted(dirty):
            try:
                index_files.rebuild(self.p, scope)
            except (DriveUnavailable, OSError) as e:
                log.warning("index rebuild for %s postponed: %s", scope, e)
                self.p.mark_dirty(scope)

    # ---- thread --------------------------------------------------------------------------------

    def start(self) -> None:
        # every scope with filed files gets its index refreshed once after a restart
        for r in self.p.db.query("SELECT DISTINCT scope FROM file WHERE status = 'filed'"):
            self.p.mark_dirty(r["scope"])
        crypto.prune_stale(self.p.cfg.home, max_age_s=0)  # W18: nothing is in flight yet
        secure.normalize_legacy_holds(self.p)  # review fix wave B (1): no held row stays `filing`
        self._thread = threading.Thread(target=self._run, name="harbor-files-loop", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the loop must survive one bad item
                log.exception("harbor-files tick failed")
            self._stop.wait(self.p.cfg.spool_scan_s)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def health(self) -> dict:
        """Never touches HomeData or blocks: cached drive status, queue counts."""
        why = self.p.age.status()
        # held files are stored as `failed` + hold_reason: counted as `held`, not as failures
        counts = {
            r["st"]: r["n"]
            for r in self.p.db.query(
                "SELECT CASE WHEN status = 'failed' AND hold_reason IS NOT NULL THEN 'held' ELSE status"
                " END AS st, COUNT(*) AS n FROM file GROUP BY st"
            )
        }
        return {
            "ok": True,
            "service": "harbor-files",
            "schema": self.p.db.schema_version(),
            "drive": self.p.homedata.last_status,
            "busy": bool(self.busy or (self.p.gate is not None and self.p.gate.busy)),
            "last_tick_age_s": None if self.last_tick is None else round(time.time() - self.last_tick, 1),
            "counts": counts,
            # W18: encryption readiness (never reads the private key) and the auto-file threshold
            "encryption": {
                "ready": why is None,
                "reason": why,
                "held": secure.held_count(self.p),
            },
            "auto_file": autofile.stats(self.p),
            "audio": self.audio.health(),  # W17
        }
