"""W17: the audio lane and voice notes on the harbor-files side (files/lanes/audio*.py).

Offline: temp app home and temp 'HomeData' mount (tests/files_helpers.py); ffprobe/ffmpeg are a fake
runner that records every argv; transcribe-svc is a fake client that writes the same output
markers the real service writes. Never runs ffmpeg, MLX, Claude or touches /Volumes/HomeData.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from files_helpers import Env

from agent_harbor.config import AUTHORIZED_USER_ID
from agent_harbor.files import callers, exit, spool
from agent_harbor.files.lanes import audio
from agent_harbor.files.lanes.audio_runner import WAIT_BASE_S
from agent_harbor.files.lanes.runner import enrich_root
from agent_harbor.files.lanes.tools import CmdResult
from agent_harbor.files.lanes.transcribe_client import TranscriberRefused, TranscriberUnavailable
from agent_harbor.worker import runner_file_enrich as wfe

OWNER = str(AUTHORIZED_USER_ID)
SPEECH = " ".join(["hola", "doctor", "la", "cita", "es", "el", "martes"] * 6)  # 42 words


def mp3(n: int) -> bytes:
    return b"ID3\x03\x00\x00\x00\x00\x00\x0a" + b"\x00" * 10 + b"\xff\xfb\x90\x64" + bytes([n]) * 400


def oga(n: int) -> bytes:
    return b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x13OpusHead\x01\x01" + bytes([n]) * 40


def wav_bytes() -> bytes:
    return (
        b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
    )


class FakeAV:
    """ffprobe / ffmpeg stand-in. Records argv, writes the output file of transcode and cut."""

    def __init__(self, duration=120.0, tags=None, silences=""):
        self.calls: list[list[str]] = []
        self.duration = duration
        self.tags = tags or {}
        self.silence_out = silences

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        name = Path(argv[0]).name
        if name == "ffprobe":
            return CmdResult(
                0,
                json.dumps(
                    {
                        "format": {"duration": str(self.duration), "format_name": "mp3", "tags": self.tags},
                        "streams": [{"codec_type": "audio", "codec_name": "mp3"}],
                    }
                ),
            )
        if "silencedetect" in " ".join(argv):
            return CmdResult(0, self.silence_out)
        Path(argv[-1]).write_bytes(wav_bytes())
        return CmdResult(0, "")

    def ffmpeg_calls(self):
        return [c for c in self.calls if Path(c[0]).name == "ffmpeg"]


class FakeTranscriber:
    """transcribe-svc stand-in: same job ids, same output markers (<stem>.done last)."""

    def __init__(self, text=SPEECH, lang="es"):
        self.down: str | None = None
        self.refuse = False
        self.fail_first = False
        self.submitted: list[tuple[str, str, str]] = []
        self.text = text  # str or callable(stem) -> segments
        self.lang = lang

    def submit(self, audio_path, out_dir, job_id, language=None):
        if self.down:
            raise TranscriberUnavailable(self.down)
        if self.refuse:
            raise TranscriberRefused("refusing path")
        self.submitted.append((str(audio_path), str(out_dir), job_id))
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(audio_path).stem
        if self.fail_first and job_id.endswith("-a1"):
            (out / f"{stem}.error.json").write_text(json.dumps({"reason": "mlx crashed"}))
            return {"id": job_id}
        segs = self.text(stem) if callable(self.text) else [
            {"start": 0.0, "end": 19.0, "text": self.text, "avg_logprob": -0.3, "no_speech_prob": 0.02}
        ]  # fmt: skip
        tr = {
            "version": 1,
            "job_id": job_id,
            "language": self.lang,
            "model": "large-v3-turbo",
            "segments": segs,
        }
        (out / f"{stem}.transcript.json").write_text(json.dumps(tr))
        (out / f"{stem}.txt").write_text("x")
        (out / f"{stem}.done").write_text("{}")
        return {"id": job_id}

    def get(self, job_id):
        return {"status": "done"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg_bin", lambda: "/opt/homebrew/bin/ffmpeg")
    monkeypatch.setattr(audio, "ffprobe_bin", lambda: "/opt/homebrew/bin/ffprobe")
    e = Env(tmp_path, lanes=True, audio=True)  # W9 tick on: its .txt sidecar writer and sensitive scrub
    e.av = FakeAV()
    e.ts = FakeTranscriber()
    lane = e.svc.audio
    lane.runner, lane.client = e.av, e.ts
    e.now = [1_000_000.0]
    lane.clock = lambda: e.now[0]
    yield e
    e.db.close()


def drop(env, content, name="memo.mp3", intent="archive", caption=None, trusted=True) -> None:
    env.n += 1
    hid = f"h{env.n}"
    payload = env.cfg.tmp_dir / f"pilot-{hid}.bin"
    payload.write_bytes(content)
    src = {"original_name": name, "chat_id": "1", "message_id": str(env.n)}
    if trusted:
        src.update(channel="telegram", sender_id=OWNER)
    if caption:
        src["caption"] = caption
    spool.write_handoff(
        env.cfg.spool_in,
        {"v": 1, "id": hid, "caller": "pilot", "intent": intent, "file": str(payload), "source": src},
    )


def run(env, n=1):
    for _ in range(n):
        env.svc.tick()


def file_row(env, fid=None):
    if fid is None:
        return env.db.one("SELECT * FROM file ORDER BY file_id DESC LIMIT 1")
    return env.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))


def answer_verdict(env, fid, **over):
    v = {
        "kind": "other", "title": "Cita con el doctor", "doc_date": "", "category": "health",
        "subfolder": "dr-lopez", "tags": ["doctor"], "people": ["Dr Lopez"], "orgs": [], "amounts": [],
        "dates": [{"date": "2026-11-03", "what": "cita"}], "summary": "Cita el martes. Action items: llamar.",
        "text": "", "sensitive": False, "sensitive_reason": "", "confidence": 0.9, "reasons": ["doctor"],
    }  # fmt: skip
    v.update(over)
    done = enrich_root(env.home) / "done"
    done.mkdir(parents=True, exist_ok=True)
    (done / f"a1-f{fid}.json").write_text(
        json.dumps({"v": 1, "request_id": 1, "file_id": fid, "ok": True, "verdict": v, "cost_usd": 0.01})
    )
    (enrich_root(env.home) / "pending" / f"a1-f{fid}.json").unlink(missing_ok=True)


# ---- pure parts ----------------------------------------------------------------------------------


def test_chunk_plan_cuts_at_silences_near_ten_minutes_with_overlap():
    found = audio.parse_silences(
        "[silencedetect @ 0x1] silence_start: 590.1\n[silencedetect @ 0x1] silence_end: 591.9 | d: 1.8\n"
        "[silencedetect @ 0x1] silence_start: 1230\n[silencedetect @ 0x1] silence_end: 1231 | d: 1\n"
    )
    plan = audio.plan_chunks(1500.0, found)
    assert [(c.keep_from, c.keep_to) for c in plan] == [(0.0, 591.0), (591.0, 1230.5), (1230.5, None)]
    assert plan[1].start == 589.0 and plan[2].start == 1228.5  # 2 s overlap
    # no silence in the window: hard cut at the target
    assert [c.keep_from for c in audio.plan_chunks(1500.0, [])] == [0.0, 600.0, 1200.0]
    assert len(audio.plan_chunks(650.0, [])) == 1 and not audio.needs_split(650.0)


def test_merge_offsets_times_and_drops_overlap_duplicates():
    c0, c1 = audio.Chunk(0, 0.0, 600.0, 0.0, 600.0), audio.Chunk(1, 598.0, 900.0, 600.0, None)
    t0 = {
        "language": "es",
        "segments": [{"start": 0, "end": 5, "text": "uno"}, {"start": 596, "end": 599, "text": "dos"}],
    }
    tres = {"start": 3, "end": 6, "text": "tres", "words": [{"start": 3, "end": 4, "word": "tres"}]}
    t1 = {"language": "en", "segments": [{"start": 0, "end": 1.5, "text": "dos"}, tres]}
    tr, text = audio.merge([(c1, t1), (c0, t0)], 7, 900.0)
    assert text == "uno\ndos\ntres\n"
    assert tr["segments"][2]["start"] == 601.0 and tr["segments"][2]["words"][0]["start"] == 601.0
    assert tr["language"] == "es" and tr["languages"] == ["en", "es"] and len(tr["chunks"]) == 2


def test_speech_or_music_signals_and_samples():
    pr = audio.Probe(200.0, tags={"artist": "Soda Stereo", "album": "Canción animal"})
    assert audio.hint([], "archive", pr, "x.mp3") == ("music", "tags")
    assert audio.hint(["transcribe please"], "archive", pr, "x.mp3") == ("speech", "caption")
    assert audio.hint(["música"], "instruction", audio.Probe(5.0), "v.oga") == ("music", "caption")
    assert audio.hint([], "instruction", audio.Probe(5.0), "v.oga") == ("speech", "arrival")
    assert (
        audio.hint([], "archive", audio.Probe(60.0, tags={"title": "New Recording 3"}), "a.m4a")[0]
        == "speech"
    )
    assert audio.hint([], "archive", audio.Probe(60.0), "clip.mp3") == (None, "")
    music = {"segments": [{"text": "♪ ♪", "no_speech_prob": 0.9}]}
    quiet = {"segments": []}
    talk = {"segments": [{"text": SPEECH, "avg_logprob": -0.4, "no_speech_prob": 0.01}]}
    assert [audio.sample_verdict(t, 20) for t in (music, quiet, talk)] == ["music", "music", "speech"]
    assert audio.decide_samples(["music", "speech", "music"]) == "music"
    assert audio.decide_samples(["music", "speech", None]) is None
    assert audio.decide_samples(["speech"]) == "speech"
    assert len(audio.sample_windows(30.0)) == 1 and len(audio.sample_windows(600.0)) == 3


# ---- the lane ------------------------------------------------------------------------------------


def test_music_by_tags_is_cataloged_only_never_transcribed(env):
    env.av.tags = {"artist": "Soda Stereo", "album": "Signos", "title": "Persiana americana", "genre": "Rock"}
    drop(env, mp3(1), name="persiana.mp3")
    run(env)
    f = file_row(env)
    assert f["status"] == "awaiting_confirm" and f["duration_s"] == 120.0
    prop = [e for e in env.events() if e["kind"] == "proposal"][-1]["proposed"]
    assert prop["category"] == "media" and prop["subject"] == "soda-stereo"
    assert prop["title"] == "Soda Stereo - Persiana americana" and "rock" in prop["tags"]
    assert env.ts.submitted == [] and env.av.ffmpeg_calls() == []  # no WAV, no transcriber
    assert not list(enrich_root(env.home).glob("pending/*.json"))


def test_speech_archive_transcribed_summarized_and_filed_with_sidecars(env):
    env.av.tags = {"title": "New Recording", "encoder": "com.apple.VoiceMemos"}
    drop(env, mp3(2), name="cita doctor.m4a")
    run(env, 2)  # submit, then the markers are read on the next tick
    f = file_row(env)
    fid = f["file_id"]
    # one transcribe-svc job, input and output on the internal disk under <home>/tmp
    assert len(env.ts.submitted) == 1
    a, out, job = env.ts.submitted[0]
    assert a.startswith(str(env.home / "tmp" / "audio-lane")) and out.startswith(str(env.home / "tmp"))
    assert job == f"hf{fid}-audio-a1"
    # transcript searchable; summary request in text mode, kind transcript, readable by the worker
    assert "doctor" in env.db.one("SELECT content FROM file_text WHERE file_id = ?", (fid,))["content"]
    req_path = enrich_root(env.home) / "pending" / f"a1-f{fid}.json"
    req = json.loads(req_path.read_text())
    assert req["mode"] == "text" and req["text_kind"] == "transcript" and req["model"] == "sonnet"
    parsed = wfe.parse_request(req, 1, fid, env.home)
    assert parsed["text_kind"] == "transcript" and "doctor" in parsed["text"]
    assert "audio recording" in wfe.build_prompt(parsed, None)
    assert f["status"] == "processing"

    answer_verdict(env, fid, category="home", subfolder="plomero")
    run(env)
    f = file_row(env, fid)
    assert f["status"] == "awaiting_confirm" and f["classified_by"] == "model:sonnet"
    assert "Action items" in f["summary"]
    assert env.db.one("SELECT 1 FROM entity WHERE file_id = ? AND kind = 'person'", (fid,)) is not None
    exit.decide(env.p, callers.get(env.db, "pilot"), fid, "accept")
    run(env)
    names = env.mount_files()
    assert any(n.endswith(".transcript.json") and "/library/home/plomero/" in n for n in names)
    assert any(n.endswith(".txt") and "/library/home/plomero/" in n for n in names)
    assert not (env.home / "transcripts" / "files" / f"{fid}.transcript.json").exists()
    assert not (env.home / "tmp" / "audio-lane" / str(fid)).exists()


def test_sensitive_recording_keeps_no_transcript(env):
    """A recording classed health (sensitive by default): no text in the catalog, no sidecars."""
    env.av.tags = {"title": "Recording"}
    drop(env, mp3(9), name="consulta.m4a")
    run(env, 2)
    fid = file_row(env)["file_id"]
    answer_verdict(env, fid)  # health / dr-lopez
    run(env)
    assert file_row(env, fid)["sensitivity"] == "sensitive"
    exit.decide(env.p, callers.get(env.db, "pilot"), fid, "accept")
    run(env, 2)
    assert not [n for n in env.mount_files() if n.endswith((".transcript.json", ".txt"))]
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = ?", (fid,)) is None
    assert not (env.home / "transcripts" / "files" / f"{fid}.transcript.json").exists()


def test_transcriber_down_waits_and_retries_without_blocking(env):
    env.ts.down = "not ready: model large-v3-turbo not in the cache"
    env.av.tags = {"title": "Recording"}
    drop(env, mp3(3))
    run(env, 3)
    fid = file_row(env)["file_id"]
    job = env.db.one("SELECT * FROM job WHERE file_id = ? AND stage = 'audio'", (fid,))
    assert job["status"] == "waiting" and "not ready" in job["error"]
    assert [e["kind"] for e in env.events()].count("audio_waiting") == 1  # told once
    assert env.svc.health()["audio"]["waiting_for_transcriber"] == 1
    # the file is still the owner's to decide meanwhile; other files keep moving
    assert file_row(env, fid)["status"] in exit.DECIDABLE
    env.ts.down = None
    run(env)
    assert env.ts.submitted == []  # back-off: not before next_try_at
    env.now[0] += WAIT_BASE_S * 4 + 1
    run(env)
    assert len(env.ts.submitted) == 1
    assert (
        env.db.one("SELECT status FROM job WHERE file_id = ? AND stage = 'audio'", (fid,))["status"]
        == "running"
    )


def test_unclear_sample_asks_and_the_answer_is_scope_checked(env):
    env.av.duration = 300.0
    env.ts.text = lambda stem: [{"start": 0, "end": 20, "text": "la la la oh", "avg_logprob": -1.5,
                                 "no_speech_prob": 0.2}]  # fmt: skip
    drop(env, mp3(4), name="clip.mp3")
    run(env, 2)
    fid = file_row(env)["file_id"]
    assert len(env.ts.submitted) == 3 and all("sample-" in s[0] for s in env.ts.submitted)
    assert "audio_question" in [e["kind"] for e in env.events()]
    with pytest.raises(exit.NotFound):
        env.svc.audio.answer(callers.get(env.db, "family"), fid, "transcribe")
    assert env.svc.audio.answer(callers.get(env.db, "pilot"), fid, "catalog") == {"status": "catalog"}
    with pytest.raises(exit.DecisionError):
        env.svc.audio.answer(callers.get(env.db, "pilot"), fid, "catalog")  # already answered
    run(env)
    prop = [e for e in env.events() if e["kind"] == "proposal"][-1]["proposed"]
    assert prop["category"] == "media" and prop["confidence"] == 1.0
    assert len(env.ts.submitted) == 3  # never fully transcribed


def test_long_file_is_chunked_and_a_failed_chunk_is_retried_once(env):
    env.av.duration = 1500.0
    env.av.tags = {"title": "Media recording"}
    env.ts.fail_first = True
    drop(env, mp3(5))
    run(env, 3)
    jobs = [s[2] for s in env.ts.submitted]
    fid = file_row(env)["file_id"]
    assert sorted(j for j in jobs if j.endswith("-a1")) == [f"hf{fid}-chunk-00{i}-a1" for i in range(3)]
    assert sorted(j for j in jobs if j.endswith("-a2")) == [f"hf{fid}-chunk-00{i}-a2" for i in range(3)]
    assert (enrich_root(env.home) / "pending" / f"a1-f{fid}.json").is_file()


def test_voice_note_is_an_instruction_then_retired_to_trash(env):
    drop(env, oga(6), name="voice-1.oga", intent="instruction")
    run(env, 2)
    f = file_row(env)
    ev = [e for e in env.events() if e["kind"] == "transcript"]
    assert len(ev) == 1 and "doctor" in ev[0]["text"] and ev[0]["saved"] is False and ev[0]["handoff"] == "h1"
    run(env)
    f = file_row(env, f["file_id"])
    assert f["status"] == "rejected" and f["inbox_path"] is None
    assert any("/_trash/" in n for n in env.mount_files())  # kept 30 days, not filed
    assert env.db.one("SELECT decided_by FROM decision WHERE file_id = ?", (f["file_id"],))["decided_by"] == (
        "auto:voice-note"
    )
    assert not list(enrich_root(env.home).glob("pending/*.json"))  # no summary of an instruction
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = ?", (f["file_id"],)) is None


def test_spoken_save_this_also_files_the_voice_note(env):
    env.ts.text = f"guarda esto por favor {SPEECH}"
    drop(env, oga(7), name="voice-2.oga", intent="instruction")
    run(env, 2)
    fid = file_row(env)["file_id"]
    assert [e for e in env.events() if e["kind"] == "transcript"][0]["saved"] is True
    assert (enrich_root(env.home) / "pending" / f"a1-f{fid}.json").is_file()
    assert file_row(env, fid)["status"] == "processing"


def test_voice_note_transcription_failure_tells_the_caller(env):
    env.ts.refuse = True
    drop(env, oga(8), name="voice-3.oga", intent="instruction")
    run(env, 2)
    assert "could not transcribe" in [e for e in env.events() if e["kind"] == "failed"][0]["error"]
    assert file_row(env)["status"] == "rejected"


def test_worker_claims_audio_requests_and_w9_ignores_their_verdicts(env):
    pending = enrich_root(env.home) / "pending"
    pending.mkdir(parents=True)
    (pending / "a1-f9.json").write_text("{}")
    claimed = wfe.claim(enrich_root(env.home))
    assert claimed is not None and claimed.name == "a1-f9.json"
    done = enrich_root(env.home) / "done"
    done.mkdir(parents=True)
    (done / "a3-f9.json").write_text(json.dumps({"request_id": 3, "file_id": 9, "ok": True}))
    assert env.svc.lanes.collect() == 0 and (done / "a3-f9.json").exists()  # not W9's to refuse


# ---- integration (wave B): cost rows, W19 video soundtracks, /reprocess -------------------------


def audio_rows(env, fid):
    return env.db.query("SELECT * FROM enrich_request WHERE file_id = ? AND lane = 'audio'", (fid,))


def test_audio_summary_cost_is_recorded_as_an_enrich_request_row(env):
    env.av.tags = {"title": "New Recording", "encoder": "com.apple.VoiceMemos"}
    drop(env, mp3(11), name="nota.m4a")
    run(env, 2)
    fid = file_row(env)["file_id"]
    assert audio_rows(env, fid) == []  # nothing open in enrich_request: the state file drives it
    answer_verdict(env, fid, category="home", subfolder="plomero")
    run(env)
    (r,) = audio_rows(env, fid)
    assert (r["status"], r["mode"], r["model"], r["cost_usd"], r["purpose"]) == (
        "done",
        "text",
        "sonnet",
        0.01,
        "file",
    )
    assert json.loads(r["verdict"])["category"] == "home"
    # an untrusted recording: skipped, recorded with its reason, no model
    drop(env, mp3(12), name="otro.m4a", trusted=False)
    run(env, 2)
    (s,) = audio_rows(env, file_row(env)["file_id"])
    assert s["status"] == "skipped" and "Q11" in s["reason"] and s["model"] is None


# W19 side (fake avconvert/qlmanage) for the video tests
from test_files_lanes_more import FakeTools, mp4  # noqa: E402

from agent_harbor.files import reprocess  # noqa: E402
from agent_harbor.files.lanes import more  # noqa: E402
from agent_harbor.files.lanes.runner import request_name  # noqa: E402


@pytest.fixture
def venv(env):
    env.tools = FakeTools()
    env.svc.lanes.runner = env.tools
    env.av.tags = {"title": "Recording"}  # the soundtrack is speech by its tags: no sample round
    run(env)  # the audio lane's first tick creates the hand-off spool (switches W19's extraction on)
    assert (more.audio_spool(env.home) / "pending").is_dir()
    return env


def w9_answer(env, rid, fid, **over):
    v = {
        "kind": "photo", "title": "Cumpleaños", "doc_date": "", "category": "family", "subfolder": "",
        "tags": ["party"], "people": [], "orgs": [], "amounts": [], "dates": [], "summary": "Una fiesta.",
        "text": "", "sensitive": False, "sensitive_reason": "", "confidence": 0.5, "reasons": ["cake"],
    }  # fmt: skip
    v.update(over)
    done = enrich_root(env.home) / "done"
    done.mkdir(parents=True, exist_ok=True)
    name = request_name(rid, fid)
    (enrich_root(env.home) / "pending" / name).unlink(missing_ok=True)
    (done / name).write_text(
        json.dumps({"v": 1, "request_id": rid, "file_id": fid, "ok": True, "verdict": v})
    )


def test_video_soundtrack_is_transcribed_and_attached_to_the_video(venv):
    env = venv
    drop(env, mp4(), name="cumple.mp4")
    run(env)  # W19 lane (keyframe request + hand-off), then the audio lane takes the hand-off
    fid = file_row(env)["file_id"]
    root = more.audio_spool(env.home)
    assert not list((root / "pending").glob("*.json")) and not list((root / "payload").glob("*"))
    run(env)  # transcript markers read
    a, _, job = env.ts.submitted[0]
    assert job == f"hf{fid}-audio-a1" and a.startswith(str(env.home / "tmp" / "audio-lane" / str(fid)))
    assert "doctor" in env.db.one("SELECT content FROM file_text WHERE file_id = ?", (fid,))["content"]
    assert env.db.one("SELECT 1 FROM derived WHERE file_id = ? AND kind = 'transcript_json'", (fid,))
    req = json.loads((enrich_root(env.home) / "pending" / f"a1-f{fid}.json").read_text())
    assert req["lane"] == "audio" and req["text_kind"] == "transcript" and req["trusted"] is True
    # the video's own meta/duration are W19's, not the soundtrack's
    assert file_row(env, fid)["duration_s"] == 12.5
    assert env.db.one("SELECT COUNT(*) FROM derived WHERE file_id = ? AND kind = 'meta'", (fid,))[0] == 1

    (vreq,) = env.db.query("SELECT * FROM enrich_request WHERE file_id = ? AND lane = 'video'", (fid,))
    w9_answer(env, vreq["request_id"], fid)
    answer_verdict(env, fid)  # the soundtrack's summary says health / dr-lopez
    run(env)
    f = env.db.one(
        "SELECT f.*, c.path AS cat FROM file f JOIN category c USING (category_id) WHERE file_id = ?", (fid,)
    )
    assert f["cat"] == "family" and f["sensitivity"] == "normal"  # the video's proposal is untouched
    assert env.db.one(
        "SELECT 1 FROM derived WHERE file_id = ? AND kind = 'summary' AND params_hash = 'soundtrack'", (fid,)
    )
    assert env.db.one("SELECT 1 FROM entity WHERE file_id = ? AND value = 'Dr Lopez'", (fid,))
    (r,) = audio_rows(env, fid)
    assert r["status"] == "done" and r["cost_usd"] == 0.01
    assert env.db.one("SELECT status FROM job WHERE file_id = ? AND stage = 'audio'", (fid,))[0] == "done"
    exit.decide(env.p, callers.get(env.db, "pilot"), fid, "accept")
    run(env, 2)
    names = env.mount_files()
    video = next(n for n in names if n.endswith(".mp4"))
    stem = video[: -len(".mp4")]
    assert f"{stem}.transcript.json" in names and f"{stem}.txt" in names  # next to the video


def test_private_video_soundtrack_transcribed_locally_never_sent(venv):
    env = venv
    drop(env, mp4(), name="privado.mp4", caption="privado")
    run(env, 2)
    fid = file_row(env)["file_id"]
    assert len(env.ts.submitted) == 1  # transcribed on this machine
    assert not list((enrich_root(env.home) / "pending").glob("*.json"))  # nothing for Claude at all
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = ?", (fid,)) is None
    assert env.db.one("SELECT 1 FROM derived WHERE file_id = ? AND kind = 'transcript_json'", (fid,)) is None
    (r,) = audio_rows(env, fid)
    assert r["status"] == "skipped" and "private" in r["reason"]
    # no catalog-only proposal from the audio lane: only W19's (skipped) keyframe one
    assert [e["kind"] for e in env.events()].count("proposal") == 1


def test_untrusted_video_soundtrack_follows_the_q11_switch(venv):
    env = venv
    drop(env, mp4(), name="reenviado.mp4", trusted=False)
    run(env, 2)
    fid = file_row(env)["file_id"]
    assert "doctor" in env.db.one("SELECT content FROM file_text WHERE file_id = ?", (fid,))["content"]
    assert not list((enrich_root(env.home) / "pending").glob("a*.json"))
    (r,) = audio_rows(env, fid)
    assert r["status"] == "skipped" and "Q11" in r["reason"]


def test_handoff_that_breaks_the_contract_is_dropped(venv):
    env = venv
    drop(env, mp4(), name="x.mp4")
    root = more.audio_spool(env.home)
    env.svc.audio.consume_handoffs = lambda: 0  # hold the hand-off to tamper with it
    run(env)
    fid = file_row(env)["file_id"]
    h = root / "pending" / f"v{fid}.json"
    body = json.loads(h.read_text())
    body["parent_sha256"] = "0" * 64
    h.write_text(json.dumps(body))
    del env.svc.audio.consume_handoffs
    assert env.svc.audio.consume_handoffs() == 0
    assert not h.exists() and not (root / "payload" / f"v{fid}.m4a").exists()
    assert env.db.one("SELECT 1 FROM job WHERE file_id = ? AND stage = 'audio'", (fid,)) is None


def test_reprocess_audio_refresh_resends_the_stored_transcript(env):
    env.av.tags = {"title": "New Recording", "encoder": "com.apple.VoiceMemos"}
    drop(env, mp3(13), name="junta.m4a")
    run(env, 2)
    fid = file_row(env)["file_id"]
    answer_verdict(env, fid, category="home", subfolder="plomero", confidence=0.5)
    run(env)
    exit.decide(env.p, callers.get(env.db, "pilot"), fid, "accept")
    run(env)
    assert file_row(env, fid)["status"] == "filed"
    text_before = env.db.one("SELECT content FROM file_text WHERE file_id = ?", (fid,))["content"]
    assert reprocess.request(env.p, callers.get(env.db, "pilot"), fid)["mode"] == "refresh"
    run(env)
    (p,) = (enrich_root(env.home) / "pending").glob("r*.json")
    req = json.loads(p.read_text())
    assert (req["lane"], req["mode"], req.get("text_kind")) == ("audio", "text", "transcript")
    assert wfe.parse_request(req, req["request_id"], fid, env.home)["text"] == text_before
    done = enrich_root(env.home) / "done"
    v = {
        "kind": "other", "title": "Junta con el plomero", "doc_date": "", "category": "home", "subfolder": "",
        "tags": [], "people": [], "orgs": [], "amounts": [], "dates": [], "summary": "Nuevo resumen.",
        "text": "CLAUDE TEXT", "sensitive": False, "sensitive_reason": "", "confidence": 0.9, "reasons": [],
    }  # fmt: skip
    p.unlink()
    body = {
        "v": 1,
        "request_id": req["request_id"],
        "file_id": fid,
        "ok": True,
        "verdict": v,
        "cost_usd": 0.02,
    }
    (done / p.name).write_text(json.dumps(body))
    run(env)
    f = file_row(env, fid)
    assert (
        f["status"] == "filed"
        and f["title"].startswith("Junta con el plomero")
        and f["summary"] == "Nuevo resumen."
    )
    # the transcript is not replaced by Claude's text
    assert env.db.one("SELECT content FROM file_text WHERE file_id = ?", (fid,))["content"] == text_before
    r = env.db.one("SELECT * FROM enrich_request WHERE purpose = 'refresh'")
    assert (r["lane"], r["status"], r["cost_usd"]) == ("audio", "done", 0.02)


def test_reprocess_audio_lane_mode_starts_the_audio_lane_again(env):
    env.av.tags = {"title": "New Recording", "encoder": "com.apple.VoiceMemos"}
    drop(env, mp3(14), name="memo2.m4a")
    run(env, 2)
    fid = file_row(env)["file_id"]
    pilot = callers.get(env.db, "pilot")
    reprocess.request(env.p, pilot, fid)
    run(env)
    r = env.db.one("SELECT * FROM reprocess_request")
    assert r["status"] == "failed" and "still working" in r["reason"]  # summary in flight
    answer_verdict(env, fid, confidence=0.5)
    run(env)
    assert file_row(env, fid)["status"] == "awaiting_confirm"
    n = len(env.ts.submitted)
    assert reprocess.request(env.p, pilot, fid)["mode"] == "lane"
    run(env, 2)
    assert len(env.ts.submitted) == n + 1  # transcribed again from the inbox copy
    assert (enrich_root(env.home) / "pending" / f"a1-f{fid}.json").is_file()
