"""harbor-files side of the audio lane and of voice notes (W17; FP sections 6, 6.1, 6.2, 7;
decisions 9 and 10).

Which files: landed files whose real type is audio (Ogg voice notes included) and every hand-off
with intent `instruction` (a Telegram voice note). No rule is applied to an instruction (exit.py).

Per file, a small state machine. Its state is a JSON file `<home>/data/audio-lane/<file_id>.json`
(tmp + fsync + rename; single writer, this service) plus the `job` row with stage `audio`
(running | waiting | done | failed), so a restart resumes where it stopped. No files.sqlite
migration: the numbering must stay gap-free and 0003 belongs to W18 (night plan section 1).

  prepare       inbox (HomeData) -> `<home>/tmp/audio-lane/<id>/original.<ext>` (hash checked),
                ffprobe (duration, codec, tags), speech-or-music hints (caption, arrival, tags),
                then a 16 kHz mono WAV unless it is music. Under the resource gate.
  sampling      only when the hints are not clear: three 20 s samples to transcribe-svc; 2 of 3
                decide (FP 6.1 step 4); still unclear -> `asking` (event `audio_question`,
                [Transcribe] [Catalog only], answered through POST /v1/files/<id>/audio).
  transcribing  one transcribe-svc job per ~10 min chunk (cut at silences, 2 s overlap), merged into
                `<id>.transcript.json` + text. Inputs and outputs stay under `<home>/tmp` (internal).
  enrich        archive audio only: the transcript goes to the mini worker as a `file_enrich`
                request `a<seq>-f<id>.json` (text mode, kind transcript) -> summary, people, dates,
                category -> proposal. Private caption, untrusted source with the Q11 switch closed,
                or no speech: catalog-only proposal (the owner picks), transcript still kept.
  retire        a voice note that was only an instruction: after its `transcript` event the audio
                moves to `inbox/_trash` (kept 30 days, FP decision 10/11) and the file is `rejected`
                with decision `auto:voice-note`. "save this" / "guarda esto" (caption or spoken)
                files it as well: it continues as archive audio.
  music         catalog only (FP decision 9): category `media`, title from the tags, never sent to
                the transcriber beyond the sample check.

Video soundtracks (integration (wave B)): W19 hands a video's audio track over by contract v1
(files/lanes/more.py, `<home>/spool/audio-in/`). This lane creates that spool (which switches the
extraction on), takes each hand-off in its tick, moves the payload into the work dir and runs it
through the same prepare / sampling / transcribing stages under the VIDEO's file_id (state source
"video"). Differences: no inbox copy (the payload is the source), no music or catalog-only
proposal, no question when the samples are unclear (it is just not transcribed), and the summary
never changes the video's category or proposal (W19's keyframe lane owns it): it only adds a
summary row, entities and the catalog summary if empty. Trust and the "private" caption are
recomputed from the video's file_source (the hand-off carries no trust flags): private ->
transcribed locally but nothing stored and never sent to Claude; untrusted -> Q11 switch as for
every lane. The transcript gets the same `.transcript.json` / `.txt` sidecars next to the video.

Cost (integration (wave B)): files.sqlite 0004 allows lane 'audio' in enrich_request. Each summary
outcome (answer, timeout, skip) adds a FINISHED enrich_request row (lane 'audio') with the cost and
usage, like the other lanes. The `a<seq>-f<id>` exchange and the state file stay as they were;
those rows are never pending/claimed, so W9's requeue and /reprocess never act on them.

transcribe-svc down, not installed, "not ready" (no model) or its queue full: the file waits
(`job` status `waiting`, back-off 30 s doubling to 10 min) and the caller gets one
`audio_waiting` event. Nothing blocks: other files keep moving, the owner can still decide the file.
Speech is transcribed only by transcribe-svc on this machine; music is never transcribed.
Everything runs on the service's worker thread, never in an asyncio loop.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path, PurePosixPath

from agent_harbor.files import catalog
from agent_harbor.files import exit as fexit
from agent_harbor.files.homedata import DriveUnavailable
from agent_harbor.files.lanes import audio, more, policy
from agent_harbor.files.lanes import verdict as fverdict
from agent_harbor.files.lanes.runner import (
    CLAIM_TIMEOUT_S,
    DEADLINE_S,
    ENRICH_PROCESSOR,
    ENRICH_VERSION,
    MAX_ATTEMPTS,
    MAX_VERDICT_BYTES,
    REQUEST_VERSION,
    TEXT_BUDGET,
    enrich_model,
    enrich_root,
    pinned_version,
    staging_root,
)
from agent_harbor.files.lanes.transcribe_client import (
    TranscribeClient,
    TranscriberRefused,
    TranscriberUnavailable,
)
from agent_harbor.files.paths import inbox_path, slug
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.resources import ResourceBusy

log = logging.getLogger("agent_harbor.files.lanes.audio")

STAGE = "audio"  # job.stage
PER_TICK = 3  # new files started per tick
ACTIVE_PER_TICK = 50
POLL_S = 60.0  # ask transcribe-svc about a job without markers at most this often
BUSY_RETRY_S = 30.0
WAIT_BASE_S = 30.0
WAIT_MAX_S = 600.0
MAX_JOB_ATTEMPTS = 2  # per sample or chunk: one retry after an error file
MAX_AUDIO_S = 6 * 3600.0  # longer than this: catalog only (transcribe-svc takes 2 h per job)
MAX_TRANSCRIPT_BYTES = 50 * 1024 * 1024
EVENT_TEXT_MAX = 12_000  # characters of transcript in a `transcript` event (event files <= 64 KB)
SAVE_RE = re.compile(r"(?i)(?<![\w])(save this|save it|gu[aá]rda(?:lo| esto))(?![\w])")
_ENRICH_NAME = re.compile(r"^a(\d+)-f(\d+)\.json$")
_HANDOFF_NAME = re.compile(r"^v(\d+)\.json$")  # W19 contract v1 (files/lanes/more.py)
HANDOFF_PER_TICK = 3
MAX_HANDOFF_BYTES = 64 * 1024
_CONFIDENCE = {"caption": 1.0, "human": 1.0, "tags": 0.9, "sample": 0.75}
FINAL = ("done", "failed")

NEW_SQL = (
    "SELECT f.file_id FROM file f WHERE f.status = 'landed' AND f.inbox_path IS NOT NULL"
    " AND (f.detected_type = 'audio' OR f.mime IN ('application/ogg', 'video/ogg')"
    "      OR EXISTS (SELECT 1 FROM file_source s WHERE s.file_id = f.file_id AND s.intent = 'instruction'))"
    " AND NOT EXISTS (SELECT 1 FROM job j WHERE j.file_id = f.file_id AND j.stage = 'audio')"
    " ORDER BY f.landed_at, f.file_id LIMIT ?"
)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def is_audio_file(f) -> bool:
    """Files this lane owns as audio (same test as NEW_SQL)."""
    return f["detected_type"] == "audio" or (f["mime"] or "") in ("application/ogg", "video/ogg")


def _is_video(st: dict | None) -> bool:
    return bool(st) and st.get("source") == "video"


def _numv(v, kind=float):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return kind(v)


def save_requested(captions: list[str | None], text: str | None) -> bool:
    """FP decision 10: "save this" / "guarda esto" in the caption or the spoken words."""
    return any(c and SAVE_RE.search(c) for c in captions) or bool(text and SAVE_RE.search(text))


class AudioLane:
    def __init__(
        self,
        p: Pipeline,
        lanes=None,
        runner: audio.Runner | None = None,
        client: TranscribeClient | None = None,
        clock=time.time,
        pinned: str | None = None,
    ):
        self.p = p
        self.lanes = lanes  # W9 Lanes: shared text/verdict storage (same rules for every lane)
        self.runner = runner or audio.run
        self.client = client or TranscribeClient(p.cfg.home)
        self.clock = clock
        self.pinned = pinned or pinned_version()
        home = Path(p.cfg.home)
        self.state_dir = home / "data" / "audio-lane"
        self.work_root = home / "tmp" / "audio-lane"  # transcribe-svc reads and writes only here
        self.transcripts = home / "transcripts" / "files"  # merged transcript until its sidecar
        self.enrich = enrich_root(home)
        self.text_root = staging_root(home)  # worker reads request text only under staging/lanes
        self.handoffs = more.audio_spool(home)  # integration (wave B): W19 video soundtracks
        self._lock = threading.RLock()

    # ---- state ---------------------------------------------------------------------------------

    def _state_path(self, fid: int) -> Path:
        return self.state_dir / f"{int(fid)}.json"

    def load(self, fid: int) -> dict | None:
        with self._lock:
            try:
                st = json.loads(self._state_path(fid).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            return st if isinstance(st, dict) else None

    def _save(self, fid: int, st: dict) -> None:
        with self._lock:
            _write_atomic(self._state_path(fid), json.dumps(st, ensure_ascii=False, sort_keys=True).encode())

    def _job(self, fid: int, status: str, error: str | None = None) -> None:
        now = self.p.db.now()
        with self.p.db.tx() as c:
            c.execute(
                "INSERT INTO job (file_id, stage, status, attempts, error, started_at, finished_at)"
                " VALUES (?, ?, ?, 1, ?, ?, ?)"
                " ON CONFLICT(file_id, stage) DO UPDATE SET status = excluded.status,"
                " error = excluded.error, finished_at = excluded.finished_at",
                (fid, STAGE, status, (error or None) and error[:500], now, now if status in FINAL else None),
            )

    def work(self, fid: int) -> Path:
        return self.work_root / str(int(fid))

    def _heavy(self):
        return (
            self.p.gate.heavy(max_wait_s=1, poll_s=1) if self.p.gate is not None else contextlib.nullcontext()
        )

    def _sources(self, fid: int):
        return self.p.db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (fid,))

    # ---- tick ----------------------------------------------------------------------------------

    def tick(self) -> dict:
        stats = {"started": 0, "steps": 0, "verdicts": 0, "sidecars": 0, "handoffs": 0}
        stats["verdicts"] = self.collect()
        stats["handoffs"] = self.consume_handoffs()
        for r in self.p.db.query(NEW_SQL, (PER_TICK,)):
            self.begin(int(r["file_id"]))
            stats["started"] += 1
        now = self.clock()
        for r in self.p.db.query(
            "SELECT file_id FROM job WHERE stage = ? AND status IN ('running', 'waiting')"
            " ORDER BY job_id LIMIT ?",
            (STAGE, ACTIVE_PER_TICK),
        ):
            fid = int(r["file_id"])
            try:
                self.step(fid, now)
                stats["steps"] += 1
            except DriveUnavailable:
                raise  # the service stops HomeData work for this tick
            except Exception as e:  # noqa: BLE001 - one odd file must not block the others
                log.exception("audio lane of file %s failed", fid)
                st = self.load(fid) or {"file_id": fid, "intent": "archive"}
                self._give_up(fid, st, f"audio lane error: {type(e).__name__}")
        self.scrub_transcripts()
        try:
            stats["sidecars"] = self.write_sidecars()
        except (DriveUnavailable, OSError) as e:
            log.warning("transcript sidecars postponed: %s", e)
        return stats

    def begin(self, fid: int) -> None:
        srcs = self._sources(fid)
        intent = srcs[0]["intent"] if srcs else "archive"
        st = {"v": 1, "file_id": fid, "intent": intent, "stage": "prepare", "created": self.clock()}
        self._save(fid, st)
        self._job(fid, "running")
        with self.p.db.tx() as c:
            c.execute(
                "UPDATE file SET status = 'processing', updated_at = ? WHERE file_id = ?"
                " AND status = 'landed'",
                (self.p.db.now(), fid),
            )

    def step(self, fid: int, now: float) -> None:
        st = self.load(fid)
        f = self.p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
        if f is None:
            self._job(fid, "failed", "file row missing")
            return
        if st is None:  # state lost (deleted by hand): start again from the inbox copy
            if not is_audio_file(f):  # a video soundtrack has no inbox audio to start from
                self._job(fid, "failed", "audio state lost")
                return
            self.begin(fid)
            st = self.load(fid) or {}
        stage = st.get("stage")
        if stage in FINAL:
            self._job(fid, stage, st.get("error"))
            return
        # a file held for the encryption key is `failed` + hold_reason (review fix wave B, 1): not over
        if f["status"] in ("rejected", "failed", "duplicate") and not f["hold_reason"] and stage != "retire":
            self._finish(fid, st, "done", f"file is {f['status']}")
            return
        if now < float(st.get("next_try_at") or 0):
            return
        # a stage that finished goes straight into the next one (a voice note should not wait a
        # tick per stage); bounded, and it stops as soon as a stage waits or nothing changed
        for _ in range(6):
            handler = getattr(self, f"_stage_{stage}", None)
            if handler is None:
                self._give_up(fid, st, f"unknown stage {stage!r}")
                return
            handler(fid, f, st, now)
            waits = now < float(st.get("next_try_at") or 0)
            if st.get("stage") == stage or st.get("stage") in FINAL or waits:
                return
            stage = st["stage"]
            f = self.p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
            if f is None:
                return

    # ---- prepare -------------------------------------------------------------------------------

    def _stage_prepare(self, fid: int, f, st: dict, now: float) -> None:
        work = self.work(fid)
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        video = _is_video(st)
        ext = "m4a" if video else (re.sub(r"[^a-z0-9]", "", (f["ext"] or "").lower())[:6] or "bin")
        src = work / f"original.{ext}"
        if not src.is_file():
            if video:  # the hand-off payload was the only copy (W19 extracts it once)
                self._give_up(fid, st, "video audio track missing")
                return
            if not f["inbox_path"]:
                self._give_up(fid, st, "no inbox copy to read")
                return
            try:
                self.p.homedata.copy_out(
                    PurePosixPath(f["inbox_path"]), src, f["sha256"], f["size"], tag=str(fid)
                )
            except DriveUnavailable:
                raise
            except OSError as e:  # hash mismatch, inbox copy missing
                self._give_up(fid, st, f"staging copy failed: {e}")
                return
        captions = [s["caption"] for s in self._sources(fid)]
        try:
            with self._heavy():
                pr = audio.probe(src, self.runner)
                kind, by = audio.hint(captions, st.get("intent") or "archive", pr, f["original_name"] or "")
                if kind != "music" and pr.duration_s <= MAX_AUDIO_S:
                    audio.transcode(src, work / "audio.wav", self.runner)
        except ResourceBusy:
            st["next_try_at"] = now + BUSY_RETRY_S
            self._save(fid, st)
            return
        except audio.AudioToolError as e:
            self._give_up(fid, st, str(e))
            return
        params = pr.as_params()
        # a video keeps W19's duration and `meta` row; its soundtrack's probe stays in the state
        if not video:
            with self.p.db.tx() as c:
                c.execute(
                    "UPDATE file SET duration_s = ?, updated_at = ? WHERE file_id = ?",
                    (round(pr.duration_s, 2), self.p.db.now(), fid),
                )
                c.execute(
                    "INSERT INTO derived (file_id, kind, inline, processor, processor_version, params_hash,"
                    " created_at) VALUES (?, 'meta', ?, ?, ?, ?, ?)",
                    (fid, json.dumps(params, sort_keys=True), audio.PROCESSOR, audio.VERSION, _hash(params),
                     self.p.db.now()),
                )  # fmt: skip
        src.unlink(missing_ok=True)  # the WAV (or nothing, for music) is all the next steps need
        st.update(duration=pr.duration_s, probe=params, kind=kind, kind_by=by)
        if pr.duration_s > MAX_AUDIO_S:
            self._give_up(fid, st, f"audio is {pr.duration_s / 3600:.1f} h, too long to transcribe")
            return
        if kind == "music":
            st["stage"] = "music"
        elif kind == "speech":
            st["stage"] = "transcribing"
        else:
            st["stage"] = "sampling"
        self._save(fid, st)
        if kind == "music":
            self._stage_music(fid, f, st, now)

    # ---- speech or music: samples and the question --------------------------------------------

    def _restart(self, fid: int, st: dict, why: str) -> None:
        log.warning("audio lane of file %s restarts from the inbox copy: %s", fid, why)
        for k in ("samples", "chunks", "next_try_at"):
            st.pop(k, None)
        st["stage"] = "prepare"
        st["restarts"] = int(st.get("restarts") or 0) + 1
        if st["restarts"] > 3:
            self._give_up(fid, st, why)
            return
        self._save(fid, st)

    def _stage_sampling(self, fid: int, f, st: dict, now: float) -> None:
        work, wav = self.work(fid), self.work(fid) / "audio.wav"
        if "samples" not in st:
            if not wav.is_file():
                self._restart(fid, st, "decoded audio missing")
                return
            items = []
            try:
                for i, (start, length) in enumerate(audio.sample_windows(float(st["duration"]))):
                    dest = work / f"sample-{i}.wav"
                    audio.cut(wav, dest, start, length, self.runner)
                    items.append({"name": f"sample-{i}", "input": str(dest), "length": length, "attempt": 1})
            except audio.AudioToolError as e:
                self._give_up(fid, st, str(e))
                return
            st["samples"] = items
            self._save(fid, st)
        if not self._drive(fid, st, "samples", now):
            self._save(fid, st)
            return
        verdicts = []
        for it in st["samples"]:
            tr = self._read_result(fid, it) if it.get("status") == "done" else None
            verdicts.append(audio.sample_verdict(tr, float(it["length"])) if tr is not None else None)
        kind = audio.decide_samples(verdicts)
        st["sample_verdicts"] = verdicts
        for it in st["samples"]:
            Path(it["input"]).unlink(missing_ok=True)
        if kind is None and _is_video(st):
            # integration (wave B): no question for a video's soundtrack, it is just not transcribed
            st["note"] = "speech unclear: soundtrack not transcribed"
            self._finish(fid, st, "done")
            return
        if kind is None:
            st["stage"] = "asking"
            self._save(fid, st)
            self.p.emit(
                "audio_question",
                fid,
                {"name": f["original_name"], "question": "song or speech", "duration_s": st.get("duration")},
            )
            return
        st.update(kind=kind, kind_by="sample", stage="music" if kind == "music" else "transcribing")
        self._save(fid, st)

    def _stage_asking(self, fid: int, f, st: dict, now: float) -> None:
        return  # waiting for the owner's [Transcribe] / [Catalog only] (answer below)

    def answer(self, caller, fid: int, choice: str) -> dict:
        """The owner's answer to `audio_question`, relayed by `caller` (scope-checked)."""
        if choice not in ("transcribe", "catalog"):
            raise fexit.DecisionError("choice must be transcribe or catalog")
        f = self.p.db.one("SELECT scope FROM file WHERE file_id = ?", (fid,))
        if f is None or not caller.allows(f["scope"]):
            raise fexit.NotFound(fid)
        with self._lock:
            st = self.load(fid)
            if st is None or st.get("stage") != "asking":
                raise fexit.DecisionError("no open question for this file", 409)
            if choice == "transcribe":
                st.update(kind="speech", kind_by="human", stage="transcribing")
            else:
                st.update(kind="music", kind_by="human", stage="music")
            st["next_try_at"] = 0
            self._save(fid, st)
        return {"status": "transcribing" if choice == "transcribe" else "catalog"}

    def _stage_music(self, fid: int, f, st: dict, now: float) -> None:
        """Catalog only (FP decision 9): `media`, title and subject from the tags."""
        if _is_video(st):  # a video's music soundtrack: nothing to add, the video keeps its proposal
            st["note"] = "music: soundtrack not transcribed"
            self._finish(fid, st, "done")
            return
        tags = (st.get("probe") or {}).get("tags") or {}
        artist = tags.get("artist") or tags.get("album_artist")
        title = (
            " - ".join(x for x in (artist, tags.get("title")) if x)
            or PurePosixPath(f["original_name"] or "").stem
        )
        words = ["music"] + ([tags["genre"]] if tags.get("genre") else [])
        v = {
            "category": "media",
            "subject": (slug(artist, 40) or None) if artist else None,
            "title": policy.mask_ids(title[:200]) or None,
            "tags": words,
            "confidence": _CONFIDENCE.get(st.get("kind_by") or "", 0.75),
            "sensitive": False,
        }
        self._propose(fid, v)
        self._finish(fid, st, "done")

    # ---- transcription -------------------------------------------------------------------------

    def _stage_transcribing(self, fid: int, f, st: dict, now: float) -> None:
        work, wav = self.work(fid), self.work(fid) / "audio.wav"
        if "chunks" not in st:
            if not wav.is_file():
                self._restart(fid, st, "decoded audio missing")
                return
            dur = float(st["duration"])
            try:
                if audio.needs_split(dur):
                    with self._heavy():
                        plan = audio.plan_chunks(dur, audio.silences(wav, self.runner))
                        items = []
                        for ch in plan:
                            dest = work / f"chunk-{ch.index:03d}.wav"
                            audio.cut(wav, dest, ch.start, ch.end - ch.start, self.runner)
                            items.append(
                                {"name": dest.stem, "input": str(dest), "chunk": ch.as_dict(), "attempt": 1}
                            )
                else:
                    whole = audio.Chunk(0, 0.0, round(dur, 3), 0.0, None)
                    items = [{"name": "audio", "input": str(wav), "chunk": whole.as_dict(), "attempt": 1}]
            except ResourceBusy:
                st["next_try_at"] = now + BUSY_RETRY_S
                self._save(fid, st)
                return
            except audio.AudioToolError as e:
                self._give_up(fid, st, str(e))
                return
            st["chunks"] = items
            self._save(fid, st)
        if not self._drive(fid, st, "chunks", now):
            self._save(fid, st)
            return
        failed = [it for it in st["chunks"] if it.get("status") != "done"]
        if failed:
            self._give_up(fid, st, f"transcription failed: {failed[0].get('error') or 'unknown error'}")
            return
        parts = []
        for it in st["chunks"]:
            tr = self._read_result(fid, it)
            if tr is None:
                self._give_up(fid, st, "a transcript file is unreadable")
                return
            parts.append((audio.Chunk.from_dict(it["chunk"]), tr))
        transcript, text = audio.merge(parts, fid, float(st["duration"]))
        _write_atomic(self.transcripts / f"{fid}.transcript.json",
                      json.dumps(transcript, ensure_ascii=False, indent=1).encode())  # fmt: skip
        st.update(language=transcript["language"], chars=len(text), stage="transcribed")
        self._save(fid, st)
        shutil.rmtree(work, ignore_errors=True)  # WAV and chunk outputs are merged now
        self._after_transcript(fid, f, st, text)

    def _stage_transcribed(self, fid: int, f, st: dict, now: float) -> None:
        """Resume after a crash between the merge and the next stage."""
        local = self.transcripts / f"{fid}.transcript.json"
        try:
            tr = json.loads(local.read_text(encoding="utf-8"))
            text = "\n".join(str(s.get("text") or "").strip() for s in tr.get("segments") or []).strip()
        except (OSError, ValueError):
            self._restart(fid, st, "merged transcript missing")
            return
        self._after_transcript(fid, f, st, text + "\n" if text else "")

    def _after_transcript(self, fid: int, f, st: dict, text: str) -> None:
        srcs = self._sources(fid)
        captions = [s["caption"] for s in srcs]
        private = policy.is_private(captions)
        instruction = st.get("intent") == "instruction"
        keep = (not instruction) or save_requested(captions, text)
        if instruction:
            first = srcs[0] if srcs else None
            cut = len(text) > EVENT_TEXT_MAX
            self.p.emit(
                "transcript",
                fid,
                {
                    "text": text[:EVENT_TEXT_MAX].strip(),
                    "cut": cut,
                    "empty": not text.strip(),
                    "language": st.get("language"),
                    "duration_s": st.get("duration"),
                    "received_at": first["received_at"] if first is not None else None,
                    "saved": keep,
                },
            )
        if not keep:  # an instruction only: the transcript lives in the conversation, not here
            (self.transcripts / f"{fid}.transcript.json").unlink(missing_ok=True)
            st["stage"] = "retire"
            self._save(fid, st)
            return
        st["intent_saved"] = instruction
        with self.p.db.tx() as c:
            c.execute(
                "UPDATE file SET language = COALESCE(?, language), updated_at = ? WHERE file_id = ?",
                (st.get("language"), self.p.db.now(), fid),
            )
            if not private:  # the merged JSON becomes `<stem>.transcript.json` once filed
                c.execute(
                    "INSERT INTO derived (file_id, kind, processor, processor_version, created_at)"
                    " VALUES (?, 'transcript_json', ?, ?, ?)",
                    (fid, audio.TRANSCRIPT_PROCESSOR, audio.VERSION, self.p.db.now()),
                )
        if private:
            (self.transcripts / f"{fid}.transcript.json").unlink(missing_ok=True)
        elif text.strip() and self.lanes is not None:
            # file_text + a `text` derived row -> searchable, `<stem>.txt` sidecar (W9 writer);
            # nothing is stored for a sensitive file (FP decision 5)
            self.lanes._store_text(fid, text, audio.TRANSCRIPT_PROCESSOR, audio.VERSION)
            self._reindex_if_filed(fid)  # a video may be filed before its soundtrack is transcribed
        first = srcs[0] if srcs else None
        trusted = first is not None and policy.is_trusted(first["channel"], first["sender_id"])
        reason = None
        if private:
            reason = "caption says private: not sent to Claude"
        elif not text.strip():
            reason = "no speech found"
        elif not trusted and not policy.untrusted_enrich_open(self.p.cfg.home, self.pinned):
            reason = "untrusted source: cataloged without enrichment (Q11 switch off)"
        if reason is not None:
            self._ledger(fid, st, "skipped", reason, mode="none", trusted=trusted)
            self._local(fid, st, reason, sensitive=private)  # no-op for a video soundtrack
            st["note"] = reason
            self._finish(fid, st, "done")
            return
        st["stage"] = "enrich"
        st["enrich"] = {"seq": 0, "attempts": 0, "status": None, "trusted": trusted}
        self._save(fid, st)
        text_path = self.text_root / f"audio-{fid}" / "transcript.txt"
        _write_atomic(text_path, text.encode("utf-8"))

    # ---- transcribe-svc jobs -------------------------------------------------------------------

    def _out(self, fid: int, it: dict) -> Path:
        return self.work(fid) / "out" / f"a{int(it['attempt'])}"

    def _read_result(self, fid: int, it: dict) -> dict | None:
        p = self._out(fid, it) / f"{it['name']}.transcript.json"
        try:
            if p.stat().st_size > MAX_TRANSCRIPT_BYTES:
                return None
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _retry_item(self, it: dict, why: str) -> None:
        if int(it["attempt"]) < MAX_JOB_ATTEMPTS:
            it["attempt"] = int(it["attempt"]) + 1
            it.pop("job_id", None)
        else:
            it["status"], it["error"] = "failed", why[:300]

    def _drive(self, fid: int, st: dict, key: str, now: float) -> bool:
        """Submit, poll and collect the transcribe-svc jobs of `st[key]`. True when every item is
        final (done or failed). The output markers on the internal disk are the truth; the API is
        only used to submit and to notice a lost job."""
        all_final = True
        for it in st[key]:
            if it.get("status") in FINAL:
                continue
            out = self._out(fid, it)
            name = it["name"]
            if (out / f"{name}.done").is_file() and (out / f"{name}.transcript.json").is_file():
                it["status"] = "done"
                continue
            err = out / f"{name}.error.json"
            if err.is_file():
                try:
                    why = str(json.loads(err.read_text(encoding="utf-8")).get("reason") or "error")
                except (OSError, ValueError):
                    why = "error"
                self._retry_item(it, why)
                if it.get("status") in FINAL:
                    continue
                out = self._out(fid, it)  # the retry writes into its own attempt directory
                err = out / f"{name}.error.json"
            all_final = False
            if not Path(it["input"]).is_file():
                self._restart(fid, st, "chunk audio missing")
                return False
            job_id = f"hf{fid}-{name}-a{int(it['attempt'])}"
            try:
                if not it.get("job_id"):
                    self.client.submit(Path(it["input"]), out, job_id)
                    it.update(job_id=job_id, polled=now)
                elif now - float(it.get("polled") or 0) >= POLL_S:
                    it["polled"] = now
                    job = self.client.get(job_id)
                    if job is None:
                        it.pop("job_id", None)  # transcribe-svc lost it (job table reset): resubmit
                    elif job.get("status") == "failed" and not err.is_file():
                        self._retry_item(it, str(job.get("reason") or "failed"))
                        if it.get("status") in FINAL:
                            continue
            except TranscriberUnavailable as e:
                self._wait(fid, st, now, str(e))
                return False
            except TranscriberRefused as e:
                it["status"], it["error"] = "failed", str(e)[:300]
                continue
            self._clear_wait(fid, st)
        return all_final

    def _wait(self, fid: int, st: dict, now: float, why: str) -> None:
        n = int(st.get("wait_n") or 0)
        st["wait_n"] = n + 1
        st["waiting_since"] = st.get("waiting_since") or now
        st["next_try_at"] = now + min(WAIT_MAX_S, WAIT_BASE_S * (2**n))
        st["waiting_for"] = why[:300]
        self._job(fid, "waiting", f"waiting for the transcriber: {why}")
        if not st.get("waiting_emitted"):
            st["waiting_emitted"] = True
            self.p.emit(
                "audio_waiting",
                fid,
                {
                    "message": "the transcriber is not available right now;"
                    " it will be transcribed when it is back"
                },
            )
        log.info("file %s waits for transcribe-svc: %s", fid, why)

    def _clear_wait(self, fid: int, st: dict) -> None:
        if st.get("waiting_since") is not None or st.get("wait_n"):
            st.update(waiting_since=None, wait_n=0, waiting_for=None)
            self._job(fid, "running")

    # ---- enrichment (file_enrich on the mini worker, text mode) --------------------------------

    def _req_name(self, seq: int, fid: int) -> str:
        return f"a{int(seq)}-f{int(fid)}.json"

    def _stage_enrich(self, fid: int, f, st: dict, now: float) -> None:
        e = st["enrich"]
        if e.get("status") is None:
            self._request(fid, f, st, now)
            return
        name = self._req_name(e["seq"], fid)
        if now - float(e.get("created") or now) > DEADLINE_S:
            why = "no summary in time (is the mini worker running?)"
            self._ledger(fid, st, "failed", why)
            self._enrich_failed(fid, st, why, final=True)
            return
        claimed = (self.enrich / "claimed" / name).is_file()
        pending = (self.enrich / "pending" / name).is_file()
        done = (self.enrich / "done" / name).is_file()
        if claimed and not e.get("claimed_at"):
            e["claimed_at"] = now
            self._save(fid, st)
            return
        stuck = claimed and now - float(e.get("claimed_at") or now) > CLAIM_TIMEOUT_S
        lost = not claimed and not pending and not done
        if stuck or lost:
            for d in ("claimed", "pending"):
                (self.enrich / d / name).unlink(missing_ok=True)
            self._ledger(fid, st, "failed", "the worker did not finish the request")
            self._enrich_failed(fid, st, "the worker did not finish the request")

    def _request(self, fid: int, f, st: dict, now: float) -> None:
        e = st["enrich"]
        text_path = self.text_root / f"audio-{fid}" / "transcript.txt"
        try:
            exists = text_path.is_file()  # the transcript must exist before the request
        except OSError:
            exists = False
        if not exists:
            self._restart(fid, st, "transcript text for the summary missing")
            return
        first = self._sources(fid)[:1]
        cats = [r["path"] for r in self.p.db.query("SELECT path FROM category WHERE level = 1 ORDER BY path")]
        seq = int(e.get("seq") or 0) + 1
        req = {
            "v": REQUEST_VERSION,
            "request_id": seq,
            "file_id": fid,
            "lane": "audio",
            "mode": "text",
            "text_kind": "transcript",
            "model": enrich_model(),  # FP decision 7; task 0077: the model policy
            "trusted": bool(e.get("trusted")),
            "input": None,
            "text": str(text_path),
            "text_budget": TEXT_BUDGET,
            "categories": cats,
            "caption": (first[0]["caption"] if e.get("trusted") and first else None),
            "original_name": f["original_name"],
            "mime": f["mime"],
            "type_mismatch": bool(f["type_mismatch"]),
            "pages": None,
        }
        try:
            _write_atomic(self.enrich / "pending" / self._req_name(seq, fid),
                          json.dumps(req, ensure_ascii=False, sort_keys=True).encode())  # fmt: skip
        except OSError as ex:
            self._enrich_failed(fid, st, f"could not queue the summary: {ex}", final=True)
            return
        e.update(seq=seq, status="pending", created=now, claimed_at=None, model=req["model"])
        self._save(fid, st)

    def _enrich_failed(self, fid: int, st: dict, why: str, final: bool = False) -> None:
        e = st["enrich"]
        e["attempts"] = int(e.get("attempts") or 0) + 1
        if not final and e["attempts"] < MAX_ATTEMPTS:
            e.update(status=None, last_error=why[:300])  # a new request next step
            self._save(fid, st)
            return
        e.update(status="failed", last_error=why[:300])
        self._local(fid, st, why)
        self._finish(fid, st, "done", why)

    def collect(self) -> int:
        """Verdicts of audio requests (`done/a*.json`; W9 collects only `r*`)."""
        n = 0
        done = self.enrich / "done"
        if not done.is_dir():
            return 0
        cats = [r["path"] for r in self.p.db.query("SELECT path FROM category WHERE level = 1")]
        for path in sorted(done.glob("a*.json")):
            m = _ENRICH_NAME.match(path.name)
            if not m:
                continue
            seq, fid = int(m.group(1)), int(m.group(2))
            try:
                if path.stat().st_size > MAX_VERDICT_BYTES:
                    raise ValueError("verdict file too large")
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("request_id") != seq or data.get("file_id") != fid:
                    raise ValueError("ids do not match the file name")
            except (OSError, ValueError) as e:
                self._bad(path, f"unreadable verdict: {e}")
                continue
            st = self.load(fid)
            e = (st or {}).get("enrich") or {}
            if (
                st is None
                or st.get("stage") != "enrich"
                or e.get("seq") != seq
                or e.get("status") != "pending"
            ):
                self._bad(path, "no open audio request for this verdict")
                continue
            self._apply(fid, st, data, cats)
            path.unlink(missing_ok=True)
            n += 1
        return n

    def _bad(self, path: Path, why: str) -> None:
        log.warning("audio verdict %s refused: %s", path.name, why)
        bad = self.enrich / "bad"
        try:
            bad.mkdir(parents=True, exist_ok=True, mode=0o700)
            (bad / f"{path.name}.reason").write_text(why[:500] + "\n")
            os.replace(path, bad / path.name)
        except OSError:
            path.unlink(missing_ok=True)

    def _apply(self, fid: int, st: dict, data: dict, cats: list[str]) -> None:
        e = st["enrich"]
        for k in ("cost_usd", "duration_ms", "num_turns", "claude_version"):
            if isinstance(data.get(k), (int, float, str)) and not isinstance(data.get(k), bool):
                e[k] = data[k]
        v, err = None, None
        if data.get("ok") is True:
            try:
                v = fverdict.validate(data.get("verdict"), cats)  # model output is untrusted
            except fverdict.VerdictError as ex:
                err = f"invalid verdict: {ex}"
        else:
            err = str(data.get("error") or "the worker reported a failure")[:300]
        # integration (wave B): every worker answer is a Claude run; its cost goes to enrich_request
        self._ledger(fid, st, "done" if v is not None else "failed", err, data=data, verdict=v)
        if v is None:
            self._enrich_failed(fid, st, err or "enrichment failed", final=data.get("retry") is False)
            return
        if _is_video(st):
            self._attach_summary(fid, v)
            e["status"] = "done"
            self._finish(fid, st, "done")
            return
        tags = (st.get("probe") or {}).get("tags") or {}
        mapped = {
            "category": v["category"],
            "subject": v["subfolder"],
            "title": v["title"] or tags.get("title"),
            "doc_date": v["doc_date"],
            "tags": v["tags"],
            "summary": v["summary"],
            "confidence": v["confidence"],
            "sensitive": v["sensitive"],
        }
        self._propose(fid, mapped, by=f"model:{e.get('model') or 'claude'}")
        if self.lanes is not None:
            # people, orgs, amounts, dates, summary; never Claude's `text` over the transcript
            self.lanes._store_verdict(fid, dict(v, text=""), "")
        e["status"] = "done"
        self._finish(fid, st, "done")

    # ---- integration (wave B): cost ledger, video soundtracks ----------------------------------

    def _ledger(
        self,
        fid: int,
        st: dict,
        status: str,
        reason: str | None,
        data: dict | None = None,
        verdict: dict | None = None,
        mode: str = "text",
        trusted: bool | None = None,
    ) -> None:
        """One FINISHED enrich_request row (lane 'audio', files.sqlite 0004) per summary outcome,
        with the worker's cost and usage, so audio is counted like the other lanes. Never pending
        or claimed: W9's requeue_stale and /reprocess only look at open rows. Best effort: the
        state file remains the lane's own record, so a failed insert only loses the usage line."""
        e = st.get("enrich") or {}
        data = data or {}
        now = self.p.db.now()
        cv = data.get("claude_version")
        try:
            with self.p.db.tx() as c:
                c.execute(
                    "INSERT INTO enrich_request (file_id, lane, mode, model, trusted, status, reason,"
                    " attempts, verdict, cost_usd, duration_ms, num_turns, claude_version, created_at,"
                    " updated_at, finished_at) VALUES (?, 'audio', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        fid,
                        mode,
                        e.get("model") if mode != "none" else None,
                        int(bool(e.get("trusted") if trusted is None else trusted)),
                        status,
                        (reason or None) and str(reason)[:500],
                        int(e.get("attempts") or 0),
                        None if verdict is None else json.dumps(verdict, ensure_ascii=False, sort_keys=True),
                        _numv(data.get("cost_usd")),
                        _numv(data.get("duration_ms"), int),
                        _numv(data.get("num_turns"), int),
                        cv[:40] if isinstance(cv, str) else None,
                        now,
                        now,
                        now,
                    ),
                )
        except Exception as ex:  # noqa: BLE001 - usage bookkeeping must never stop the lane
            log.warning("audio usage row for file %s not recorded: %s", fid, ex)

    def _reindex_if_filed(self, fid: int) -> None:
        f = self.p.db.one("SELECT status, scope FROM file WHERE file_id = ?", (fid,))
        if f is not None and f["status"] == "filed":
            with self.p.db.tx() as c:
                catalog.reindex(c, fid)
            self.p.mark_dirty(f["scope"])

    def _attach_summary(self, fid: int, v: dict) -> None:
        """A video soundtrack's verdict: add a summary row, entities (kept alongside the keyframe
        verdict's) and the catalog summary when it has none. Category, subfolder, title, tags and
        the proposal stay W19's; Claude's `text` never replaces the transcript."""
        now = self.p.db.now()
        with self.p.db.tx() as c:
            if v["summary"]:
                c.execute(
                    "INSERT INTO derived (file_id, kind, inline, processor, processor_version, params_hash,"
                    " created_at) VALUES (?, 'summary', ?, ?, ?, 'soundtrack', ?)",
                    (fid, v["summary"], ENRICH_PROCESSOR, ENRICH_VERSION, now),
                )
                c.execute(
                    "UPDATE file SET summary = COALESCE(NULLIF(summary, ''), ?), updated_at = ?"
                    " WHERE file_id = ?",
                    (v["summary"], now, fid),
                )
            rows = [("person", x, None) for x in v["people"]] + [("org", x, None) for x in v["orgs"]]
            rows += [("date", d["what"] or d["date"], d["date"]) for d in v["dates"]]
            for kind, value, norm in rows:
                c.execute(
                    "INSERT INTO entity (file_id, kind, value, normalized) VALUES (?, ?, ?, ?)",
                    (fid, kind, value, norm),
                )
        self._reindex_if_filed(fid)

    def consume_handoffs(self) -> int:
        """Take W19's video soundtrack hand-offs (contract v1, files/lanes/more.py). Creating the
        spool is what switches W19's extraction on. Returns the number of hand-offs taken."""
        root = self.handoffs
        try:
            for d in (root, root / "pending", root / "payload"):
                d.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as e:
            log.warning("audio hand-off spool unavailable: %s", e)
            return 0
        n = 0
        for path in sorted((root / "pending").glob("v*.json")):
            if n >= HANDOFF_PER_TICK:
                break
            try:
                if self._take_handoff(path):
                    n += 1
            except OSError as e:  # one odd hand-off must not stop the lane
                log.warning("audio hand-off %s not taken: %s", path.name, e)
        return n

    def _drop_handoff(self, path: Path, payload: Path | None, why: str) -> None:
        log.warning("audio hand-off %s dropped: %s", path.name, why)
        path.unlink(missing_ok=True)
        if payload is not None:
            payload.unlink(missing_ok=True)

    def _take_handoff(self, path: Path) -> bool:
        m = _HANDOFF_NAME.match(path.name)
        if not m or path.is_symlink() or not path.is_file():
            return False  # not ours (tmp file, odd name): left alone; W19 prunes its own orphans
        fid = int(m.group(1))
        # the only payload path accepted, whatever the JSON says (no path from the file is trusted)
        payload = self.handoffs / "payload" / f"v{fid}.m4a"
        try:
            if path.stat().st_size > MAX_HANDOFF_BYTES:
                raise ValueError("too large")
            h = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(h, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            self._drop_handoff(path, payload, f"unreadable: {e}")
            return False
        pid = h.get("parent_file_id")
        if (
            h.get("v") != more.HANDOFF_VERSION
            or h.get("kind") != "video-audio"
            or h.get("id") != f"v{fid}"
            or isinstance(pid, bool)
            or pid != fid
            or h.get("audio") != str(payload)
        ):
            self._drop_handoff(path, payload, "does not follow contract v1")
            return False
        job = self.p.db.one("SELECT status FROM job WHERE file_id = ? AND stage = ?", (fid, STAGE))
        if job is not None and job["status"] not in FINAL:
            return False  # an earlier soundtrack of this video is still running: next tick
        f = self.p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
        if f is None or f["sha256"] != h.get("parent_sha256"):
            self._drop_handoff(path, payload, "parent video unknown or changed")
            return False
        if f["status"] in ("rejected", "failed", "duplicate") and not f["hold_reason"]:
            self._drop_handoff(path, payload, f"parent video is {f['status']}")
            return False
        if payload.is_symlink() or not payload.is_file():
            self._drop_handoff(path, None, "payload missing")
            return False
        if payload.stat().st_size != h.get("audio_bytes") or _sha256(payload) != h.get("audio_sha256"):
            self._drop_handoff(path, payload, "payload does not match its hash")
            return False
        work = self.work(fid)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, mode=0o700)
        os.replace(payload, work / "original.m4a")  # same internal disk: atomic
        # trust and "private" are NOT taken from the hand-off: _after_transcript recomputes them
        # from the video's file_source rows, as for every lane
        st = {"v": 1, "file_id": fid, "intent": "archive", "source": "video", "stage": "prepare",
              "created": self.clock()}  # fmt: skip
        self._save(fid, st)
        self._job(fid, "running")
        path.unlink(missing_ok=True)  # the hand-off is ours now: the state file carries on
        return True

    # ---- proposals -----------------------------------------------------------------------------

    def _propose(self, fid: int, v: dict, by: str = "lane:audio") -> None:
        try:
            fexit.propose(self.p, fid, v, by=by)
        except fexit.NotFound:
            return
        except fexit.DecisionError as e:
            if e.status == 409:
                log.info("file %s was decided before the audio lane finished", fid)
                return
            try:  # the subfolder is the usual culprit; the category alone is still useful
                fexit.propose(self.p, fid, dict(v, subject=None), by=by)
            except fexit.DecisionError as e2:
                log.warning("file %s: audio proposal refused: %s", fid, e2)

    def _local(self, fid: int, st: dict, reason: str, sensitive: bool = False) -> None:
        """No model verdict: `other` with confidence 0 so the owner picks (as W9 does)."""
        if _is_video(st):  # integration (wave B): the video's proposal is W19's, never touched here
            log.info("video %s soundtrack: no summary (%s)", fid, reason)
            return
        f = self.p.db.one("SELECT original_name FROM file WHERE file_id = ?", (fid,))
        tags = (st.get("probe") or {}).get("tags") or {}
        title = tags.get("title") or PurePosixPath(f["original_name"] if f else "").stem
        self._propose(
            fid,
            {
                "category": "other",
                "title": policy.mask_ids(title[:200]) or None,
                "tags": [],
                "confidence": 0.0,
                "sensitive": bool(sensitive),
            },  # fmt: skip
        )
        log.info("audio file %s cataloged without a summary: %s", fid, reason)

    def _give_up(self, fid: int, st: dict, reason: str) -> None:
        """A step failed for good. Archive audio: catalog-only proposal. A voice note: the caller
        is told, then the audio is retired like any instruction."""
        log.warning("audio lane of file %s: %s", fid, reason)
        st["error"] = reason[:500]
        if st.get("intent") == "instruction" and not st.get("intent_saved"):
            self.p.emit("failed", fid, {"error": f"could not transcribe it: {reason}"[:300]})
            st["stage"] = "retire"
            self._save(fid, st)
            self._job(fid, "running", reason)
            return
        self._local(fid, st, reason)
        self._finish(fid, st, "failed", reason)

    # ---- voice notes: retire after the instruction ---------------------------------------------

    def _stage_retire(self, fid: int, f, st: dict, now: float) -> None:
        with self.p.work_lock:
            f = self.p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
            if f is not None and f["status"] in fexit.DECIDABLE:
                if f["inbox_path"]:
                    trash = inbox_path(f["scope"], f["received_at"][:10], fid, f["safe_name"], trash=True)
                    self.p.homedata.move(PurePosixPath(f["inbox_path"]), trash)  # DriveUnavailable: retry
                now_s = self.p.db.now()
                with self.p.db.tx() as c:
                    c.execute(
                        "INSERT INTO decision (file_id, action, decided_by, decided_at) VALUES (?, 'reject',"
                        " 'auto:voice-note', ?)",
                        (fid, now_s),
                    )
                    c.execute(
                        "UPDATE file SET status = 'rejected', inbox_path = NULL, updated_at = ?"
                        " WHERE file_id = ?",
                        (now_s, fid),
                    )
        self._finish(fid, st, "failed" if st.get("error") else "done", st.get("error"))

    # ---- finish, sidecars ----------------------------------------------------------------------

    def _finish(self, fid: int, st: dict, status: str, error: str | None = None) -> None:
        st["stage"] = status
        if error:
            st["error"] = error[:500]
        st.pop("next_try_at", None)
        self._save(fid, st)
        self._job(fid, status, error)
        shutil.rmtree(self.work(fid), ignore_errors=True)
        shutil.rmtree(self.text_root / f"audio-{fid}", ignore_errors=True)

    def scrub_transcripts(self) -> None:
        """A merged transcript waiting for its sidecar is dropped when the file became sensitive,
        was rejected or failed: no transcript is written for those (FP decision 5)."""
        for r in self.p.db.query(
            "SELECT d.derived_id, d.file_id FROM derived d JOIN file f ON f.file_id = d.file_id"
            " WHERE d.kind = 'transcript_json' AND d.path IS NULL AND (f.sensitivity = 'sensitive'"
            " OR f.status IN ('rejected', 'failed'))"
        ):
            (self.transcripts / f"{int(r['file_id'])}.transcript.json").unlink(missing_ok=True)
            with self.p.db.tx() as c:
                c.execute("DELETE FROM derived WHERE derived_id = ?", (r["derived_id"],))

    def write_sidecars(self, limit: int = 10) -> int:
        """`<stem>.transcript.json` next to the filed audio (the `.txt` comes from W9's writer)."""
        n = 0
        for r in self.p.db.query(
            "SELECT d.derived_id, f.file_id, f.final_path FROM derived d JOIN file f ON f.file_id = d.file_id"
            " WHERE d.kind = 'transcript_json' AND d.path IS NULL AND f.status = 'filed'"
            " AND f.sensitivity = 'normal' AND f.final_path IS NOT NULL LIMIT ?",
            (limit,),
        ):
            local = self.transcripts / f"{int(r['file_id'])}.transcript.json"
            if not local.is_file():
                with self.p.db.tx() as c:
                    c.execute("DELETE FROM derived WHERE derived_id = ?", (r["derived_id"],))
                continue
            final = PurePosixPath(r["final_path"])
            side = final.with_name(final.stem + ".transcript.json")
            data = local.read_bytes()
            self.p.homedata.write_bytes(side, data)
            with self.p.db.tx() as c:
                c.execute(
                    "UPDATE derived SET path = ?, sha256 = ? WHERE derived_id = ?",
                    (str(side), hashlib.sha256(data).hexdigest(), r["derived_id"]),
                )
            local.unlink(missing_ok=True)
            n += 1
        return n

    def health(self) -> dict:
        counts = {
            r["status"]: r["n"]
            for r in self.p.db.query(
                "SELECT status, COUNT(*) AS n FROM job WHERE stage = ? GROUP BY status", (STAGE,)
            )
        }
        return {"jobs": counts, "waiting_for_transcriber": int(counts.get("waiting", 0))}


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def _hash(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]
