"""harbor-files side of the PDF and image lanes and of `file_enrich` (W9; FP sections 3.1, 3.5, 5).

Flow for a landed PDF or image that no rule matched (status `landed`):

  1. Staging copy: inbox (HomeData) -> `<home>/staging/lanes/<file_id>/original.<ext>`, read back and
     hash-checked (HomeData.copy_out, bounded, UUID guard). Processors never touch HomeData.
  2. Local step under the resource gate (one heavy step at a time, memory/swap/disk gates):
     pdftotext (pdf.py) or sips/mdls (image.py). Pages, size, EXIF date and GPS go to the catalog.
  3. Policy (policy.py): caption "private" -> never to Claude; untrusted source and the Q11 switch
     closed -> no enrichment. Both get a catalog-only proposal (category `other`, confidence 0,
     the file waits for the owner's [Change]); local text is still searchable unless sensitive.
  4. Otherwise a request goes to `<home>/spool/enrich/pending/r<id>-f<file>.json` and the file is
     `processing`. The mini worker (worker/runner_file_enrich.py) claims it (rename to claimed/),
     runs the restricted Claude session and writes the verdict to done/.
  5. Verdict back: validated again here (verdict.validate; model output is untrusted), ID-masked,
     then `exit.propose` (category must exist, subfolder rule, path built by code). Entities, text
     (not for sensitive files), summary and the lane outputs are `derived` rows with processor and
     version, so a file can be reprocessed later (W18 `/reprocess`).
  6. After filing: a `.txt` sidecar next to the filed copy for non-sensitive text.

W19 adds the spreadsheet, office and video lanes (more.py, sheet.py, office.py, video.py) on the
same path: same staging copy, gate, policy and request; text lanes send mode `text`, a preview or
keyframe goes as mode `image`. Extra outputs: a `schema` derived row (`.schema.json` sidecar) for
spreadsheets, a `keyframe` row for videos, and the video's audio track handed to the audio lane.

Failures never stall a file: a worker error or invalid verdict is retried once, then (and after
DEADLINE_S without an answer, e.g. the worker is off) the file gets the catalog-only proposal.
A human decision made while the file was `processing` wins; a late verdict is then dropped.
Everything here runs on the service's worker thread (FilesService.tick), never in an asyncio loop.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path, PurePosixPath

from agent_harbor.config import PINNED_CLAUDE_VERSION
from agent_harbor.db.repository import parse_iso
from agent_harbor.files import exit as fexit
from agent_harbor.files.homedata import DriveUnavailable
from agent_harbor.files.lanes import image, more, pdf, policy, tools
from agent_harbor.files.lanes import verdict as fverdict
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.resources import ResourceBusy

log = logging.getLogger("agent_harbor.files.lanes")

REQUEST_VERSION = 1
LANES = ("pdf", "image", *more.LANES)
PER_TICK = 3  # files started per tick: keeps the loop responsive
TEXT_BUDGET = 40_000  # characters of PDF text sent to Claude (FP 5: "cut to a budget")
# FP decision 7 (2026-10-28): enrichment always runs on Sonnet (model policy: never Haiku).
ENRICH_MODEL = "sonnet"  # the role default; the request's model comes from enrich_model()


def enrich_model() -> str:
    """Task 0077: the `file_enrich` role through the model policy (env HARBOR_MODEL_FILE_ENRICH,
    else Sonnet; Haiku or anything else refused). harbor-files has no settings access, so the
    `models.file_enrich` setting reaches it only through that variable for now."""
    from agent_harbor.awareness.models import model_for

    return model_for("file_enrich")
CLAIM_TIMEOUT_S = 900  # a claimed request the worker did not answer is requeued after this
DEADLINE_S = 6 * 3600  # no verdict after this: catalog-only proposal
MAX_ATTEMPTS = 2
MAX_VERDICT_BYTES = 1024 * 1024
MAX_STORED_TEXT = 200_000
ENRICH_PROCESSOR = "claude-file-enrich"
ENRICH_VERSION = "1"
_IMAGE_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
    "image/tiff": "tiff",
}


def enrich_root(home: Path) -> Path:
    return Path(home) / "spool" / "enrich"


def staging_root(home: Path) -> Path:
    return Path(home) / "staging" / "lanes"


def pinned_version() -> str:
    return os.environ.get("HARBOR_PINNED_CLAUDE_VERSION") or PINNED_CLAUDE_VERSION


def request_name(request_id: int, file_id: int) -> str:
    return f"r{int(request_id)}-f{int(file_id)}.json"


def lane_of(f) -> str | None:
    """The W9/W19 lane that reads this file row (None: no lane here; audio is W17's own runner).
    Integration (wave B): shared by start() and /reprocess so both route the same way."""
    if f["detected_type"] in ("pdf", "image"):
        return f["detected_type"]
    return more.lane_for(f["detected_type"], f["mime"], f["ext"])


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _num(v, kind=float):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return kind(v)


class Lanes:
    def __init__(self, p: Pipeline, runner: tools.Runner = tools.run, pinned: str | None = None):
        self.p = p
        self.runner = runner
        self.pinned = pinned or pinned_version()
        self.root = enrich_root(p.cfg.home)
        self.staging = staging_root(p.cfg.home)

    # ---- directories -------------------------------------------------------------------------

    def _dir(self, name: str) -> Path:
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d

    # ---- one tick ----------------------------------------------------------------------------

    def tick(self) -> dict:
        """Verdicts first (they finish work), then stale requests, then new files, then sidecars."""
        stats = {"applied": 0, "started": 0, "requeued": 0, "sidecars": 0}
        stats["applied"] = self.collect()
        stats["requeued"] = self.requeue_stale()
        for r in self.p.db.query(
            "SELECT f.file_id FROM file f WHERE f.status = 'landed'"
            " AND (f.detected_type IN ('pdf', 'image') OR " + more.CANDIDATE_SQL + ")"
            " AND f.inbox_path IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM enrich_request r WHERE r.file_id = f.file_id)"
            " AND NOT EXISTS (SELECT 1 FROM job j WHERE j.file_id = f.file_id AND j.stage = 'lane'"
            "   AND j.status IN ('done', 'failed'))"
            " ORDER BY f.landed_at, f.file_id LIMIT ?",
            (PER_TICK,),
        ):
            fid = int(r["file_id"])
            try:
                res = self.start(fid)
            except DriveUnavailable:
                raise
            except Exception as e:  # noqa: BLE001 - one odd file must not block the others forever
                log.exception("lane of file %s failed", fid)
                self._cleanup(fid)
                self._job(fid, "failed", f"lane error: {e}"[:500])
                self._local(fid, None, False, "lane error")
                continue
            if res in ("retry", "busy"):
                break  # drive not answering or machine busy: try again next tick
            stats["started"] += 1
        self.scrub_sensitive()
        more.prune_audio_orphans(self.p.cfg.home)
        try:
            stats["sidecars"] = self.write_sidecars()
        except (DriveUnavailable, OSError) as e:
            log.warning("sidecars postponed: %s", e)
        self.prune_staging()
        return stats

    # ---- step 1-4: start a file --------------------------------------------------------------

    def _job(self, file_id: int, status: str, error: str | None = None) -> None:
        now = self.p.db.now()
        with self.p.db.tx() as c:
            c.execute(
                "INSERT INTO job (file_id, stage, status, attempts, error, started_at, finished_at)"
                " VALUES (?, 'lane', ?, 1, ?, ?, ?)"
                " ON CONFLICT(file_id, stage) DO UPDATE SET status = excluded.status,"
                " attempts = attempts + 1, error = excluded.error, finished_at = excluded.finished_at",
                (file_id, status, error, now, now if status in ("done", "failed") else None),
            )

    def start(self, file_id: int) -> str:
        """Run the lane of one landed file. Returns requested | local | retry | busy | skip."""
        db = self.p.db
        f = db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
        if f is None or f["status"] != "landed" or not f["inbox_path"]:
            return "skip"
        lane = lane_of(f)
        if lane is None:  # never re-selected: the tick query skips files with a finished lane job
            self._job(file_id, "failed", "no lane for this type")
            return "skip"
        work = self.staging / str(file_id)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, mode=0o700)
        if lane == "pdf":
            ext = "pdf"
        elif lane == "image":
            ext = _IMAGE_EXT.get(f["mime"] or "", "img")
        else:
            ext = more.staging_ext(f["mime"], f["ext"])
        src = work / f"original.{ext}"
        try:
            self.p.homedata.copy_out(
                PurePosixPath(f["inbox_path"]), src, f["sha256"], f["size"], tag=str(file_id)
            )
        except DriveUnavailable as e:
            shutil.rmtree(work, ignore_errors=True)
            self._job(file_id, "waiting", str(e))
            return "retry"
        except OSError as e:  # hash mismatch, missing inbox copy: no lane, the owner decides
            shutil.rmtree(work, ignore_errors=True)
            self._job(file_id, "failed", f"staging copy failed: {e}")
            self._local(file_id, None, False, f"staging copy failed: {e}")
            return "local"
        gate = (
            self.p.gate.heavy(max_wait_s=1, poll_s=1) if self.p.gate is not None else contextlib.nullcontext()
        )
        try:
            with gate:
                extra = None
                if lane == "pdf":
                    out = pdf.run(src, work, self.runner)
                    mode, lane_text, the_input = out.mode, out.text, (src if out.mode == "pdf" else None)
                    facts = {"pages": out.pages}
                    params, processor, version = out.params, pdf.PROCESSOR, pdf.VERSION
                elif lane == "image":
                    out = image.run(src, work, f["mime"], self.runner)
                    mode, lane_text, the_input = ("image" if out.input else "none"), "", out.input
                    facts = {
                        "width": out.width,
                        "height": out.height,
                        "exif_taken_at": out.taken_at,
                        "gps_lat": out.gps_lat,
                        "gps_lon": out.gps_lon,
                    }
                    params, processor, version = out.params, image.PROCESSOR, image.VERSION
                else:  # W19: sheet, office, video
                    extra = more.run(lane, src, work, f, self.p.cfg.home, self.runner)
                    mode, lane_text, the_input = extra.mode, extra.text, extra.input
                    facts, params = extra.facts, extra.params
                    processor, version = extra.processor, extra.version
        except ResourceBusy as e:
            shutil.rmtree(work, ignore_errors=True)
            self._job(file_id, "waiting", f"waiting for resources: {e}")
            return "busy"
        # the lane routes by the REAL type (content); a mismatch with the extension is recorded
        params = dict(params, detected_mime=f["mime"], ext=f["ext"], type_mismatch=bool(f["type_mismatch"]))
        if lane_text:
            (work / "text.txt").write_text(lane_text, encoding="utf-8")
        now = db.now()
        with db.tx() as c:
            sets = {k: v for k, v in facts.items() if v is not None}
            if sets:
                c.execute(
                    "UPDATE file SET "
                    + ", ".join(f"{k} = ?" for k in sets)
                    + ", updated_at = ? WHERE file_id = ?",
                    (*sets.values(), now, file_id),
                )
            c.execute(
                "INSERT INTO derived (file_id, kind, inline, processor, processor_version, params_hash,"
                " created_at) VALUES (?, 'meta', ?, ?, ?, ?, ?)",
                (file_id, json.dumps(params, sort_keys=True), processor, version, _hash(params), now),
            )
            # W19: spreadsheet structure (no cell values) and the video keyframe record
            for kind, data in (("schema", extra and extra.schema), ("keyframe", extra and extra.keyframe)):
                if data:
                    c.execute(
                        "INSERT INTO derived (file_id, kind, inline, processor, processor_version,"
                        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            file_id,
                            kind,
                            policy.mask_ids(json.dumps(data, ensure_ascii=False, sort_keys=True)),
                            processor,
                            version,
                            now,
                        ),
                    )
        self._job(file_id, "done")
        if extra is not None and extra.audio is not None:  # W19: the audio lane takes it from here
            more.handoff_audio(self.p.cfg.home, f, extra.audio, extra.duration_s)

        srcs = db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (file_id,))
        first = srcs[0] if srcs else None
        private = policy.is_private([s["caption"] for s in srcs])
        trusted = first is not None and policy.is_trusted(first["channel"], first["sender_id"])
        reason = None
        if private:
            reason = "caption says private: not sent to Claude"
        elif mode == "none":
            reason = "no readable text or image for Claude"
        elif not trusted and not policy.untrusted_enrich_open(self.p.cfg.home, self.pinned):
            reason = "untrusted source: cataloged without enrichment (Q11 switch off)"
        if reason is not None:
            # integration (wave B): the real lane name (files.sqlite 0004 widened the CHECK)
            self._new_request(file_id, lane, "none", None, trusted, "skipped", reason)
            self._local(file_id, lane_text, private, reason)
            return "local"

        model = enrich_model()
        rid = self._new_request(file_id, lane, mode, model, trusted, "pending", None)
        cats = [r["path"] for r in db.query("SELECT path FROM category WHERE level = 1 ORDER BY path")]
        req = {
            "v": REQUEST_VERSION,
            "request_id": rid,
            "file_id": file_id,
            "lane": lane,
            "mode": mode,
            "model": model,
            "trusted": trusted,
            "input": str(the_input) if mode in ("pdf", "image") and the_input is not None else None,
            "text": str(work / "text.txt") if mode == "text" else None,
            "text_budget": TEXT_BUDGET,
            "categories": cats,
            # the caption is the owner's own words only for a trusted upload; otherwise not sent
            "caption": (first["caption"] if trusted and first is not None else None),
            "original_name": f["original_name"],
            "mime": f["mime"],
            "type_mismatch": bool(f["type_mismatch"]),
            "pages": facts.get("pages"),
        }
        body = json.dumps(req, ensure_ascii=False, sort_keys=True).encode()
        try:
            _write_atomic(work / "request.json", body)
            _write_atomic(self._dir("pending") / request_name(rid, file_id), body)
        except OSError as e:
            self._finish_request(rid, "failed", f"could not write the request: {e}")
            self._local(file_id, lane_text, False, "could not queue enrichment")
            return "local"
        with db.tx() as c:
            c.execute(
                "UPDATE file SET status = 'processing', updated_at = ? WHERE file_id = ?"
                " AND status = 'landed'",
                (db.now(), file_id),
            )
        return "requested"

    def _new_request(self, file_id, lane, mode, model, trusted, status, reason) -> int:
        now = self.p.db.now()
        with self.p.db.tx() as c:
            cur = c.execute(
                "INSERT INTO enrich_request (file_id, lane, mode, model, trusted, status, reason, created_at,"
                " updated_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    lane,
                    mode,
                    model,
                    int(bool(trusted)),
                    status,
                    reason,
                    now,
                    now,
                    now if status in ("done", "failed", "skipped") else None,
                ),
            )
            return int(cur.lastrowid)

    def _finish_request(
        self, rid: int, status: str, reason: str | None, data: dict | None = None, verdict: dict | None = None
    ) -> None:
        data = data or {}
        now = self.p.db.now()
        with self.p.db.tx() as c:
            c.execute(
                "UPDATE enrich_request SET status = ?, reason = ?, verdict = COALESCE(?, verdict),"
                " cost_usd = COALESCE(?, cost_usd), duration_ms = COALESCE(?, duration_ms),"
                " num_turns = COALESCE(?, num_turns), claude_version = COALESCE(?, claude_version),"
                " updated_at = ?, finished_at = ? WHERE request_id = ?",
                (
                    status,
                    (reason or None) and str(reason)[:500],
                    json.dumps(verdict, ensure_ascii=False, sort_keys=True) if verdict is not None else None,
                    _num(data.get("cost_usd")),
                    _num(data.get("duration_ms"), int),
                    _num(data.get("num_turns"), int),
                    str(data["claude_version"])[:40] if isinstance(data.get("claude_version"), str) else None,
                    now,
                    now,
                    rid,
                ),
            )

    # ---- catalog-only proposal ---------------------------------------------------------------

    def _local(self, file_id: int, lane_text: str | None, sensitive: bool, reason: str) -> None:
        """No model verdict: propose `other` with confidence 0 so the owner picks the category.
        The local text (PDF text layer) stays searchable unless the file is sensitive."""
        f = self.p.db.one("SELECT original_name FROM file WHERE file_id = ?", (file_id,))
        title = PurePosixPath(f["original_name"] if f else "").stem[:200] or None
        v = {
            "category": "other",
            "title": policy.mask_ids(title),
            "tags": [],
            "confidence": 0.0,
            "sensitive": bool(sensitive),
        }
        try:
            fexit.propose(self.p, file_id, v, by="lane:local")
        except (fexit.DecisionError, fexit.NotFound) as e:
            log.info("file %s: no catalog-only proposal (%s)", file_id, e)
        if lane_text:
            self._store_text(file_id, policy.mask_ids(lane_text) or "", *self._text_processor(file_id))
        log.info("file %s cataloged without enrichment: %s", file_id, reason)
        self._cleanup(file_id)

    # ---- step 5: verdicts --------------------------------------------------------------------

    def collect(self) -> int:
        n = 0
        done = self._dir("done")
        for path in sorted(done.glob("r*.json")):  # `a*` are the audio lane's (W17)
            if path.name.startswith("."):
                continue
            try:
                if path.stat().st_size > MAX_VERDICT_BYTES:
                    raise ValueError("verdict file too large")
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("not an object")
                rid, fid = int(data.get("request_id")), int(data.get("file_id"))
            except (OSError, ValueError, TypeError) as e:
                self._bad(path, f"unreadable verdict: {e}")
                continue
            row = self.p.db.one("SELECT * FROM enrich_request WHERE request_id = ?", (rid,))
            if row is None or row["file_id"] != fid or row["status"] not in ("pending", "claimed"):
                self._bad(path, "no open request for this verdict")
                continue
            self.apply(row, data)
            path.unlink(missing_ok=True)
            n += 1
        return n

    def _bad(self, path: Path, why: str) -> None:
        log.warning("enrich verdict %s refused: %s", path.name, why)
        bad = self._dir("bad")
        try:
            (bad / f"{path.name}.reason").write_text(why[:500] + "\n")
            os.replace(path, bad / path.name)
        except OSError:
            path.unlink(missing_ok=True)

    def apply(self, row, data: dict) -> str:
        """One verdict (or worker error) for an open request. Returns the request's new status."""
        rid, fid = int(row["request_id"]), int(row["file_id"])
        if "purpose" in row.keys() and row["purpose"] == "refresh":  # W18 /reprocess of a filed file
            from agent_harbor.files import reprocess  # late import: reprocess imports this module

            return reprocess.apply_refresh(self, row, data)
        f = self.p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
        if f is None or f["status"] not in ("processing", "landed"):
            self._finish_request(rid, "skipped", "decided before the verdict arrived", data)
            self._cleanup(fid)
            return "skipped"
        cats = [r["path"] for r in self.p.db.query("SELECT path FROM category WHERE level = 1")]
        v, err = None, None
        if data.get("ok") is True:
            try:
                v = fverdict.validate(data.get("verdict"), cats)
            except fverdict.VerdictError as e:
                err = f"invalid verdict: {e}"
        else:
            err = str(data.get("error") or "the worker reported a failure")[:500]
        lane_text = self._lane_text(fid)
        if v is None:
            if (
                int(row["attempts"]) + 1 < MAX_ATTEMPTS
                and data.get("retry") is not False
                and self._requeue(row)
            ):
                self._note(rid, err)
                return "pending"
            self._finish_request(rid, "failed", err, data)
            self._local(fid, lane_text, False, err or "enrichment failed")
            return "failed"
        mapped = {
            "category": v["category"],
            "subject": v["subfolder"],
            "title": v["title"],
            "doc_date": v["doc_date"],
            "tags": v["tags"],
            "summary": v["summary"],
            "confidence": v["confidence"],
            "sensitive": v["sensitive"],
        }
        by = f"model:{row['model'] or 'claude'}"
        try:
            fexit.propose(self.p, fid, mapped, by=by)
        except fexit.DecisionError as e:
            if e.status == 409:
                self._finish_request(rid, "skipped", "decided before the verdict arrived", data)
                self._cleanup(fid)
                return "skipped"
            try:  # the subfolder is the usual culprit; the category alone is still useful
                fexit.propose(self.p, fid, dict(mapped, subject=None), by=by)
            except fexit.DecisionError as e2:
                self._finish_request(rid, "failed", f"verdict refused: {e2}", data)
                self._local(fid, lane_text, False, f"verdict refused: {e2}")
                return "failed"
        self._store_verdict(fid, v, lane_text)
        self._finish_request(rid, "done", None, data, verdict=v)
        self._cleanup(fid)
        return "done"

    def _note(self, rid: int, why: str | None) -> None:
        with self.p.db.tx() as c:
            c.execute(
                "UPDATE enrich_request SET reason = ?, updated_at = ? WHERE request_id = ?",
                ((why or "")[:500] or None, self.p.db.now(), rid),
            )

    def _lane_text(self, file_id: int) -> str:
        t = self.staging / str(file_id) / "text.txt"
        try:
            return t.read_text(encoding="utf-8") if t.is_file() else ""
        except OSError:
            return ""

    def _store_verdict(self, file_id: int, v: dict, lane_text: str) -> None:
        f = self.p.db.one("SELECT sensitivity FROM file WHERE file_id = ?", (file_id,))
        sensitive = f is None or f["sensitivity"] == "sensitive"
        now = self.p.db.now()
        with self.p.db.tx() as c:
            c.execute("DELETE FROM entity WHERE file_id = ?", (file_id,))
            rows = [("person", x, None) for x in v["people"]] + [("org", x, None) for x in v["orgs"]]
            rows += [
                ("amount", f"{a['value']:g} {a['currency']}".strip(), f"{a['value']} {a['currency']}".strip())
                for a in v["amounts"]
            ]
            rows += [("date", d["what"] or d["date"], d["date"]) for d in v["dates"]]
            for kind, value, norm in rows:
                c.execute(
                    "INSERT INTO entity (file_id, kind, value, normalized) VALUES (?, ?, ?, ?)",
                    (file_id, kind, value, norm),
                )
            if v["summary"]:
                c.execute(
                    "INSERT INTO derived (file_id, kind, inline, processor, processor_version, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        "caption" if v["kind"] == "photo" else "summary",
                        v["summary"],
                        ENRICH_PROCESSOR,
                        ENRICH_VERSION,
                        now,
                    ),
                )
        # Claude's transcription (scans, document photos) wins over the PDF text layer
        if v["text"]:
            self._store_text(file_id, v["text"], ENRICH_PROCESSOR, ENRICH_VERSION, sensitive)
        elif lane_text:
            proc, ver = self._text_processor(file_id)
            self._store_text(file_id, policy.mask_ids(lane_text) or "", proc, ver, sensitive)

    def _text_processor(self, file_id: int) -> tuple[str, str]:
        """Processor of the local text: the lane's latest `meta` row (W19 has several lanes)."""
        r = self.p.db.one(
            "SELECT processor, processor_version FROM derived WHERE file_id = ? AND kind = 'meta'"
            " ORDER BY derived_id DESC LIMIT 1",
            (file_id,),
        )
        return (r["processor"], r["processor_version"]) if r is not None else (pdf.PROCESSOR, pdf.VERSION)

    def _store_text(
        self, file_id: int, text: str, processor: str, version: str, sensitive: bool | None = None
    ) -> None:
        """file_text + a `text` derived row. Sensitive files: no content anywhere (FP decision 5);
        the derived row still records that text exists and which processor made it."""
        if sensitive is None:
            f = self.p.db.one("SELECT sensitivity FROM file WHERE file_id = ?", (file_id,))
            sensitive = f is None or f["sensitivity"] == "sensitive"
        text = text[:MAX_STORED_TEXT]
        if not text.strip():
            return
        now = self.p.db.now()
        with self.p.db.tx() as c:
            cur = c.execute(
                "INSERT INTO derived (file_id, kind, inline, processor, processor_version, created_at)"
                " VALUES (?, 'text', ?, ?, ?, ?)",
                (file_id, None if sensitive else text, processor, version, now),
            )
            new = int(cur.lastrowid)
            c.execute(
                "UPDATE derived SET superseded_by = ? WHERE file_id = ? AND kind = 'text' AND superseded_by"
                " IS NULL AND derived_id != ?",
                (new, file_id, new),
            )
            if sensitive:
                c.execute("DELETE FROM file_text WHERE file_id = ?", (file_id,))
            else:
                c.execute(
                    "INSERT INTO file_text (file_id, kind, content) VALUES (?, 'text', ?)"
                    " ON CONFLICT(file_id, kind) DO UPDATE SET content = excluded.content",
                    (file_id, text),
                )

    # ---- stale requests ----------------------------------------------------------------------

    def _age_s(self, iso_s: str) -> float:
        now: datetime = self.p.db.clock()
        return (now - parse_iso(iso_s)).total_seconds()

    def _requeue(self, row) -> bool:
        """Put the request back in pending/ (attempts + 1). False if its request file is gone."""
        rid, fid = int(row["request_id"]), int(row["file_id"])
        name = request_name(rid, fid)
        src = self.staging / str(fid) / "request.json"
        try:
            for d in ("claimed", "pending"):
                (self.root / d / name).unlink(missing_ok=True)
            if not src.is_file():
                return False
            _write_atomic(self._dir("pending") / name, src.read_bytes())
        except OSError:
            return False
        with self.p.db.tx() as c:
            c.execute(
                "UPDATE enrich_request SET status = 'pending', attempts = attempts + 1, updated_at = ?"
                " WHERE request_id = ?",
                (self.p.db.now(), rid),
            )
        return True

    def _give_up(self, row, why: str) -> None:
        rid, fid = int(row["request_id"]), int(row["file_id"])
        for d in ("claimed", "pending"):
            (self.root / d / request_name(rid, fid)).unlink(missing_ok=True)
        self._finish_request(rid, "failed", why)
        f = self.p.db.one("SELECT status FROM file WHERE file_id = ?", (fid,))
        if f is not None and f["status"] in ("processing", "landed"):
            self._local(fid, self._lane_text(fid), False, why)
        else:
            self._cleanup(fid)

    def requeue_stale(self) -> int:
        n = 0
        for row in self.p.db.query(
            "SELECT * FROM enrich_request WHERE status IN ('pending', 'claimed') ORDER BY request_id"
        ):
            rid, fid = int(row["request_id"]), int(row["file_id"])
            name = request_name(rid, fid)
            if self._age_s(row["created_at"]) > DEADLINE_S:
                self._give_up(row, "no verdict in time (is the mini worker running?)")
                continue
            claimed = (self.root / "claimed" / name).is_file()
            pending = (self.root / "pending" / name).is_file()
            if claimed and row["status"] == "pending":
                with self.p.db.tx() as c:  # first time seen claimed: the claim clock starts now
                    c.execute(
                        "UPDATE enrich_request SET status = 'claimed', updated_at = ? WHERE request_id = ?",
                        (self.p.db.now(), rid),
                    )
                continue
            stuck = claimed and self._age_s(row["updated_at"]) > CLAIM_TIMEOUT_S
            lost = not claimed and not pending and not (self.root / "done" / name).is_file()
            if stuck or lost:
                if int(row["attempts"]) + 1 < MAX_ATTEMPTS and self._requeue(row):
                    n += 1
                else:
                    self._give_up(row, "the worker did not finish the request")
        return n

    # ---- sidecars, sensitive scrub, staging cleanup ------------------------------------------

    def write_sidecars(self, limit: int = 10) -> int:
        """`.txt` (and W19 `.schema.json`) next to the filed copy (FP section 5 outputs), only for
        non-sensitive files."""
        n = 0
        for r in self.p.db.query(
            "SELECT d.derived_id, d.kind, d.inline, f.final_path, f.ext FROM derived d JOIN file f"
            " ON f.file_id = d.file_id WHERE d.kind IN ('text', 'schema') AND d.superseded_by IS NULL"
            " AND d.path IS NULL AND d.inline IS NOT NULL AND f.status = 'filed'"
            " AND f.sensitivity = 'normal' AND f.final_path IS NOT NULL"
            " LIMIT ?",
            (limit,),
        ):
            final = PurePosixPath(r["final_path"])
            if r["kind"] == "schema":
                side = final.with_name(final.stem + ".schema.json")
            else:
                side = final.with_name(final.stem + (".text.txt" if r["ext"] == "txt" else ".txt"))
            data = r["inline"].encode("utf-8")
            self.p.homedata.write_bytes(side, data)
            with self.p.db.tx() as c:
                c.execute(
                    "UPDATE derived SET path = ?, sha256 = ? WHERE derived_id = ?",
                    (str(side), hashlib.sha256(data).hexdigest(), r["derived_id"]),
                )
            n += 1
        return n

    def scrub_sensitive(self) -> None:
        """A file that became sensitive later (a human [Change] to identity/health) keeps no text."""
        with self.p.db.tx() as c:
            c.execute(
                "DELETE FROM file_text WHERE file_id IN (SELECT file_id FROM file WHERE sensitivity ="
                " 'sensitive')"
            )
            c.execute(
                "UPDATE derived SET inline = NULL WHERE kind IN ('text', 'schema') AND inline IS NOT NULL"
                " AND file_id IN"
                " (SELECT file_id FROM file WHERE sensitivity = 'sensitive')"
            )

    def _cleanup(self, file_id: int) -> None:
        shutil.rmtree(self.staging / str(file_id), ignore_errors=True)

    def prune_staging(self) -> None:
        if not self.staging.is_dir():
            return
        for d in self.staging.iterdir():
            if not d.name.isdigit():
                continue
            busy = self.p.db.one(
                "SELECT 1 FROM enrich_request WHERE file_id = ? AND status IN ('pending', 'claimed')",
                (int(d.name),),
            )
            if busy is None:
                shutil.rmtree(d, ignore_errors=True)


def _hash(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]
