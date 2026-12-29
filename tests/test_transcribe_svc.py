"""W12 transcribe-svc: queue, guards, timeouts, output files and markers, neighbour calls.

Offline. mlx / mlx_whisper / numpy are FAKE packages written to a temp dir and put on the MLX
child's PYTHONPATH; nothing real is imported, no model is downloaded, /Volumes/HomeData is never
touched (HomeData paths use a fake guard on a temp mount), MediaApp and Ollama are never called
(the fetch function is injected and records every URL).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_harbor import homedata_io
from agent_harbor.files.homedata import HomeData
from agent_harbor.files.resources import Reading
from agent_harbor.transcribe import engine as engine_mod
from agent_harbor.transcribe import guards as guards_mod
from agent_harbor.transcribe.api import create_app, ensure_token
from agent_harbor.transcribe.audio import AudioError
from agent_harbor.transcribe.engine import ChildEngine, EngineError, EngineTimeout
from agent_harbor.transcribe.fileio import PathRefused, Storage
from agent_harbor.transcribe.guards import Guards, GuardTimeout
from agent_harbor.transcribe.service import NotReady, SubmitError, TranscribeService
from agent_harbor.transcribe.settings import MEDIAAPP_STATUS_URL, OLLAMA_PS_URL, TranscribeConfig
from agent_harbor.transcribe.store import JobStore

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "agent_harbor" / "transcribe"

# ---- fake MLX packages for the child process -------------------------------------------------------

FAKE_MLX_CORE = """
import json, os
__version__ = "0.0-fake"
def _rec(name, *a):
    p = os.environ.get("FAKE_MLX_LOG")
    if p:
        with open(p, "a") as f:
            f.write(json.dumps([name, *a]) + "\\n")
def set_memory_limit(n): _rec("set_memory_limit", n)
def set_cache_limit(n): _rec("set_cache_limit", n)
def clear_cache(): _rec("clear_cache")
def reset_peak_memory(): _rec("reset_peak_memory")
def get_peak_memory(): return int(os.environ.get("FAKE_MLX_PEAK", str(1500 * 1024 * 1024)))
"""
FAKE_WHISPER = """
import os, sys, time
def transcribe(audio, *, path_or_hf_repo, verbose=None, **opts):
    print("progress noise on stdout")  # must not break the protocol
    mode = open(os.environ["FAKE_MLX_MODE"]).read().strip() if os.environ.get("FAKE_MLX_MODE") else "ok"
    if mode == "sleep":
        time.sleep(60)
    if mode == "crash":
        os._exit(9)
    if mode == "error":
        raise RuntimeError("bad audio")
    assert os.environ.get("HF_HUB_OFFLINE") == "1"
    return {"text": " hola mundo", "language": opts.get("language") or "es",
            "segments": [{"start": 0.0, "end": 1.5, "text": " hola", "avg_logprob": -0.2,
                          "no_speech_prob": 0.01,
                          "words": [{"word": " hola", "start": 0.0, "end": 0.5, "probability": 0.9}]},
                         {"start": 1.5, "end": 3.0, "text": " mundo", "avg_logprob": -0.3,
                          "no_speech_prob": 0.02}],
            "_opts": sorted(opts), "_model": path_or_hf_repo, "_n": len(audio)}
"""
FAKE_NUMPY = """
float32 = "float32"
def fromfile(path, dtype=None):
    return open(path, "rb").read()
"""


@pytest.fixture
def fake_mlx(tmp_path):
    d = tmp_path / "fakemlx"
    (d / "mlx").mkdir(parents=True)
    (d / "mlx" / "__init__.py").write_text("")
    (d / "mlx" / "core.py").write_text(FAKE_MLX_CORE)
    (d / "mlx_whisper").mkdir()
    (d / "mlx_whisper" / "__init__.py").write_text(FAKE_WHISPER)
    (d / "numpy").mkdir()
    (d / "numpy" / "__init__.py").write_text(FAKE_NUMPY)
    mode = tmp_path / "mlx-mode"
    mode.write_text("ok")
    log = tmp_path / "mlx-log"
    env = {
        "PYTHONPATH": os.pathsep.join([str(d), str(ROOT / "src")]),
        "FAKE_MLX_MODE": str(mode),
        "FAKE_MLX_LOG": str(log),
    }
    return {"dir": d, "env": env, "mode": mode, "log": log}


def make_model(cfg: TranscribeConfig, name: str = "mlx-community/whisper-large-v3-turbo") -> Path:
    snap = cfg.model_cache / ("models--" + name.replace("/", "--")) / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}")
    (snap / "weights.safetensors").write_bytes(b"w")
    return snap


# ---- a test environment ------------------------------------------------------------------------------


class FakeEngine:
    """In-process stand-in for ChildEngine (the real one is tested on its own below)."""

    def __init__(self):
        self.calls = []
        self.loaded = False
        self.fail: Exception | None = None
        self.peak = 1500
        self.stopped = False

    def run(self, audio_f32, model_dir, options, timeout):
        self.calls.append({"audio": audio_f32, "model": model_dir, "options": options, "timeout": timeout})
        self.loaded = True
        if self.fail:
            raise self.fail
        return {
            "ok": True,
            "peak_mb": self.peak,
            "run_s": 0.1,
            "result": {
                "text": "hola mundo",
                "language": options.get("language", "es"),
                "segments": [
                    {"start": 0.0, "end": 1.0, "text": "hola"},
                    {"start": 1.0, "end": 2.0, "text": "mundo"},
                ],
            },
        }

    def maybe_unload(self, now=None):
        return False

    def stop(self):
        self.stopped = True


def ok_probe() -> Reading:
    return Reading(1, 100.0, 50.0)


class Env:
    def __init__(self, tmp: Path, *, probe=ok_probe, fetch=None, hd_guard=None, **cfg_kw):
        self.tmp = tmp
        self.home = tmp / "home"
        self.mount = tmp / "HomeData"
        (self.mount / "agent-harbor").mkdir(parents=True)
        self.home.mkdir()
        self.urls: list[str] = []

        def default_fetch(url, timeout):
            self.urls.append(url)
            if url == MEDIAAPP_STATUS_URL:
                return {"current_job": None, "queue_depth": 0}
            return {"models": []}

        kw = {"guard_poll_s": 0.01, "guard_max_wait_s": 0.2, **cfg_kw}
        self.cfg = TranscribeConfig(
            home=self.home, homedata_mount=self.mount, homedata_uuid="UUID-TEST", **kw
        )
        make_model(self.cfg)
        self.store = JobStore(self.home / "t.sqlite")
        hd = HomeData(self.mount, "UUID-TEST", timeout_s=2.0, guard=hd_guard or (lambda: self.mount))
        self.storage = Storage(self.cfg, hd)
        self.guards = Guards(
            self.cfg, probe=probe, fetch=fetch or default_fetch, sleep=lambda s: time.sleep(0.001)
        )
        self.engine = FakeEngine()
        self.decoded: list[Path] = []
        self.length = 3.0

        def decode(src, dest, timeout):
            dest.write_bytes(b"\0" * 64)
            self.decoded.append(src)
            return self.length

        self.svc = TranscribeService(
            self.cfg,
            self.store,
            self.storage,
            self.guards,
            self.engine,
            decode=decode,
            probe=lambda p, t: self.length,
            find_tool=lambda n: f"/opt/homebrew/bin/{n}",
        )

    def audio(self, name="nota de voz.ogg", where="tmp", data=b"OggS" + b"x" * 100) -> Path:
        base = self.home / "tmp" if where == "tmp" else self.mount / "agent-harbor" / "inbox"
        base.mkdir(parents=True, exist_ok=True)
        p = base / name
        p.write_bytes(data)
        return p


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harbor.transcribe.service.mlx_available", lambda: (True, "ok"))
    e = Env(tmp_path)
    yield e
    e.store.close()


def run_one(env: Env) -> dict:
    assert env.svc.tick()
    return env.store.get(env.store.db.execute("SELECT id FROM job ORDER BY rowid DESC").fetchone()[0])


# ---- queue, outputs, markers -------------------------------------------------------------------------


def test_job_writes_transcript_txt_and_done_marker_last(env):
    a = env.audio()
    out = env.home / "transcripts" / "x"
    job, created = env.svc.submit(str(a), str(out), language="es")
    assert created and job["status"] == "queued" and job["stem"] == "nota_de_voz"
    j = run_one(env)
    assert j["status"] == "done" and j["attempts"] == 1 and j["peak_mb"] == 1500
    t = json.loads((out / "nota_de_voz.transcript.json").read_text())
    assert t["model"] == "large-v3-turbo" and t["model_repo"] == "mlx-community/whisper-large-v3-turbo"
    assert t["segments"][0]["text"] == "hola" and t["duration_s"] == 3.0 and len(t["audio_sha256"]) == 64
    assert (out / "nota_de_voz.txt").read_text() == "hola\nmundo\n"
    done = json.loads((out / "nota_de_voz.done").read_text())
    assert done["status"] == "done" and done["job_id"] == j["id"]
    assert not (out / "nota_de_voz.error.json").exists()
    assert not [p for p in out.iterdir() if ".tmp-" in p.name]
    # the done marker is written after the two outputs
    assert (out / "nota_de_voz.done").stat().st_mtime_ns >= (out / "nota_de_voz.txt").stat().st_mtime_ns
    # decode options: MediaApp's anti-hallucination set, language passed through
    opts = env.engine.calls[0]["options"]
    assert opts["condition_on_previous_text"] is False and opts["hallucination_silence_threshold"] == 2.0
    assert opts["language"] == "es" and opts["word_timestamps"] is True
    # ffmpeg and MLX only ever saw the internal staging copy, and it is gone afterwards
    assert env.decoded[0].is_relative_to(env.cfg.staging_dir) and not env.decoded[0].exists()
    assert j["outputs"]["done"].endswith("nota_de_voz.done")


def test_one_job_at_a_time_fifo_and_idempotent_ids(env):
    out = env.home / "tmp" / "out"
    ids = [env.svc.submit(str(env.audio(f"a{i}.m4a")), str(out))[0]["id"] for i in range(3)]
    j, created = env.svc.submit(str(env.audio("a9.m4a")), str(out), job_id="fixed-1")
    again, created2 = env.svc.submit(str(env.audio("other.m4a")), str(out), job_id="fixed-1")
    assert created and not created2 and again["audio"] == j["audio"]
    order = []
    while env.svc.tick():
        order.append(env.engine.calls[-1]["audio"])
    assert len(order) == 4 and env.store.counts() == {"done": 4}
    assert [env.store.get(i)["finished_at"] for i in ids] == sorted(
        env.store.get(i)["finished_at"] for i in ids
    )


def test_queue_limit_and_input_validation(env, tmp_path):
    small = TranscribeService(
        dataclasses.replace(env.cfg, max_queue=1),
        env.store,
        env.storage,
        env.guards,
        env.engine,
        find_tool=lambda n: "/x",
    )
    out = str(env.home / "tmp" / "o")
    small.submit(str(env.audio("a.ogg")), out)
    with pytest.raises(SubmitError) as e:
        small.submit(str(env.audio("b.ogg")), out)
    assert e.value.status == 429
    for bad in (
        "/etc/passwd",
        str(env.home / "tmp" / ".." / ".." / "x.ogg"),
        "relative.ogg",
        "/Volumes/HomeData/Projects/secret.m4a",
        str(env.mount / "Projects" / "x.ogg"),
    ):
        with pytest.raises(SubmitError):
            env.svc.submit(bad, out)
    with pytest.raises(SubmitError):
        env.svc.submit(str(env.audio()), "/tmp/elsewhere")
    with pytest.raises(SubmitError):
        env.svc.submit(str(env.audio()), out, model="giant")
    with pytest.raises(SubmitError):
        env.svc.submit(str(env.audio()), out, language="es; rm -rf")
    with pytest.raises(SubmitError):
        env.svc.submit(str(env.audio()), out, job_id="../x")


def test_symlink_escape_is_refused_at_run_time(env, tmp_path):
    secret = tmp_path / "secret.ogg"
    secret.write_bytes(b"x" * 10)
    link = env.home / "tmp" / "link.ogg"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(secret)
    out = env.home / "tmp" / "o"
    env.svc.submit(str(link), str(out))
    j = run_one(env)
    assert j["status"] == "failed" and "resolves outside" in j["reason"]
    err = json.loads((out / "link.error.json").read_text())
    assert err["status"] == "failed" and not env.engine.calls


def test_failures_write_error_json_and_the_next_job_runs(env):
    out = env.home / "tmp" / "o"
    env.engine.fail = EngineError("child exploded")
    env.svc.submit(str(env.audio("bad.ogg")), str(out))
    j = run_one(env)
    assert j["status"] == "failed" and "child exploded" in j["reason"]
    assert json.loads((out / "bad.error.json").read_text())["reason"] == "child exploded"
    assert not (out / "bad.done").exists() and not list(env.cfg.staging_dir.iterdir())
    env.engine.fail = None
    env.svc.submit(str(env.audio("good.ogg")), str(out))
    assert run_one(env)["status"] == "done"
    # a retry of the failed file that succeeds removes its old error file
    env.svc.submit(str(env.audio("bad.ogg")), str(out), job_id="retry")
    run_one(env)
    assert (out / "bad.done").exists() and not (out / "bad.error.json").exists()


def test_audio_too_long_is_refused_before_mlx(env):
    env.length = 3 * 3600.0
    out = env.home / "tmp" / "o"
    env.svc.submit(str(env.audio("long.m4a")), str(out))
    j = run_one(env)
    assert j["status"] == "failed" and "limit" in j["reason"] and not env.engine.calls


def test_existing_done_marker_skips_the_work(env):
    out = env.home / "tmp" / "o"
    out.mkdir(parents=True)
    (out / "n.done").write_text("{}")
    env.svc.submit(str(env.audio("n.ogg")), str(out))
    j = run_one(env)
    assert j["status"] == "done" and "already done" in j["reason"] and not env.engine.calls


def test_restart_recovery_requeues_then_fails_after_two_interruptions(env):
    out = env.home / "tmp" / "o"
    job, _ = env.svc.submit(str(env.audio()), str(out))
    env.store.set(job["id"], "running", attempts=1)
    assert env.store.recover() == [] and env.store.get(job["id"])["status"] == "queued"
    env.store.set(job["id"], "running", attempts=2)
    assert env.store.recover() == [job["id"]] and env.store.get(job["id"])["status"] == "failed"
    w, _ = env.svc.submit(str(env.audio("w.ogg")), str(out))
    env.store.set(w["id"], "waiting")
    env.store.recover()
    assert env.store.get(w["id"])["status"] == "queued"


def test_job_timeout_scales_with_length_and_is_capped():
    cfg = TranscribeConfig()
    assert engine_mod.job_timeout(cfg, 60) == cfg.job_timeout_base_s + 90
    assert engine_mod.job_timeout(cfg, 10 * 3600) == cfg.job_timeout_max_s


# ---- guards -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reading, why",
    [
        (Reading(2, 0.0, 50.0), "memory pressure level 2"),
        (Reading(4, 0.0, 50.0), "memory pressure level 4"),
        (Reading(1, 3000.0, 50.0), "swap 3000 MB"),
        (Reading(1, 0.0, 1.0), "internal disk free"),
        (Reading(None, 0.0, 50.0), "resource probe failed"),
    ],
)
def test_guards_wait_on_memory_swap_disk_and_fail_closed(tmp_path, reading, why):
    calls = []
    g = Guards(
        TranscribeConfig(home=tmp_path, guard_poll_s=0.01, guard_max_wait_s=0.05),
        probe=lambda: reading,
        fetch=lambda u, t: calls.append(u),
        sleep=lambda s: None,
    )
    ok, reason = g.check()
    assert not ok and why in reason
    assert calls == []  # resources fail first; neighbours are not even asked
    with pytest.raises(GuardTimeout, match="waited"):
        g.wait()


def neighbours(pw, ol):
    seen = []

    def fetch(url, timeout):
        seen.append((url, timeout))
        v = pw if url == MEDIAAPP_STATUS_URL else ol
        if isinstance(v, Exception):
            raise v
        return v

    return fetch, seen


@pytest.mark.parametrize(
    "pw, ol, ok, why",
    [
        ({"current_job": None, "queue_depth": 0}, {"models": []}, True, "ok"),
        ({"current_job": {"id": 1}, "queue_depth": 0}, {"models": []}, False, "MediaApp is transcribing"),
        ({"current_job": None, "queue_depth": 2}, {"models": []}, False, "MediaApp is transcribing"),
        (ConnectionRefusedError(), ConnectionRefusedError(), True, "ok"),  # neither running: free
        (TimeoutError("slow"), {"models": []}, False, "MediaApp status unreadable"),  # unknown = wait
        ("garbage", {"models": []}, False, "MediaApp status unreadable"),
        ({}, {"models": [{"name": "qwen3:14b", "size": 9 * 1024**3}]}, False, "large model loaded"),
        ({}, {"models": [{"name": "qwen3:1.7b", "size": 2 * 1024**3}]}, True, "ok"),
        (
            {},
            {"models": [{"name": "m", "size": 9 * 1024**3, "size_vram": 5 * 1024**3}]},
            False,
            "large model",
        ),
        ({}, OSError("timed out"), False, "Ollama status unreadable"),
    ],
)
def test_neighbour_guards(tmp_path, pw, ol, ok, why):
    fetch, seen = neighbours(pw, ol)
    g = Guards(TranscribeConfig(home=tmp_path), probe=ok_probe, fetch=fetch)
    got_ok, got_why = g.check()
    assert got_ok is ok and why in got_why
    # only the two fixed read-only status URLs, each with a timeout
    assert {u for u, _ in seen} <= {MEDIAAPP_STATUS_URL, OLLAMA_PS_URL}
    assert all(0 < t <= 10 for _, t in seen)


def test_service_waits_for_mediaapp_then_runs(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harbor.transcribe.service.mlx_available", lambda: (True, "ok"))
    state = {"busy": 3}

    def fetch(url, timeout):
        if url == MEDIAAPP_STATUS_URL:
            state["busy"] -= 1
            return {"current_job": "x" if state["busy"] > 0 else None, "queue_depth": 0}
        return {"models": []}

    e = Env(tmp_path, fetch=fetch, guard_max_wait_s=5.0)
    seen = []
    e.svc._note_wait = seen.append
    e.svc.submit(str(e.audio()), str(e.home / "tmp" / "o"))
    assert run_one(e)["status"] == "done"
    assert seen and all("MediaApp is transcribing" in s for s in seen)
    e.store.close()


def test_service_gives_up_after_the_wait_limit_with_an_error_file(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harbor.transcribe.service.mlx_available", lambda: (True, "ok"))
    e = Env(tmp_path, probe=lambda: Reading(2, 0.0, 50.0))
    out = e.home / "tmp" / "o"
    e.svc.submit(str(e.audio("n.ogg")), str(out))
    j = run_one(e)
    assert j["status"] == "failed" and "memory pressure" in j["reason"] and j["attempts"] == 0
    assert (out / "n.error.json").exists() and not e.engine.calls
    e.store.close()


def test_http_get_json_refuses_any_other_url_and_uses_get(monkeypatch):
    with pytest.raises(ValueError):
        guards_mod.http_get_json("http://127.0.0.1:8787/api/transcribe", 1)
    with pytest.raises(ValueError):
        guards_mod.http_get_json("http://127.0.0.1:11434/api/generate", 1)
    seen = {}

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b'{"models": []}'

    def fake_urlopen(req, timeout):
        seen.update(method=req.get_method(), url=req.full_url, timeout=timeout, data=req.data)
        return R()

    monkeypatch.setattr(guards_mod.urllib.request, "urlopen", fake_urlopen)
    assert guards_mod.http_get_json(OLLAMA_PS_URL, 3) == {"models": []}
    assert seen == {"method": "GET", "url": OLLAMA_PS_URL, "timeout": 3, "data": None}


def test_source_never_calls_mediaapp_or_ollama_otherwise():
    """Static check: the only neighbour URLs are the two status GETs; no POST/stop/unload anywhere."""
    src = "\n".join(p.read_text() for p in PKG.glob("*.py"))
    assert set(re.findall(r"127\.0\.0\.1:(\d+)", src)) <= {"8787", "11434", "8746"}
    assert set(re.findall(r"http://127\.0\.0\.1:(?:8787|11434)/[a-z/]+", src)) == {
        MEDIAAPP_STATUS_URL,
        OLLAMA_PS_URL,
    }
    for bad in (
        "ollama stop",
        "api/generate",
        "api/transcribe",
        "keep_alive",
        "MediaApp.app/Contents",
        "localhost:8787",
        "localhost:11434",
        'subprocess.run(["ollama',
    ):
        assert bad not in src, bad
    # only child.py imports mlx; nothing imports claude or starts a model CLI
    for p in PKG.glob("*.py"):
        t = p.read_text()
        if p.name != "child.py":
            assert not re.search(r"^\s*(import|from) mlx", t, re.M), p.name
        assert not re.search(r"[\"']claude[\"' ]|claude -p|bin/claude", t), p.name  # never starts a model CLI


# ---- HomeData through homedata_io ----------------------------------------------------------------------


def test_homedata_input_and_output_use_the_guard_and_homedata_io(env, monkeypatch):
    calls = []
    real = homedata_io.run_sync

    def spy(fn, *a, timeout=5.0, **kw):
        calls.append(timeout)
        return real(fn, *a, timeout=timeout, **kw)

    monkeypatch.setattr(homedata_io, "run_sync", spy)
    a = env.audio("voz.ogg", where="homedata")
    out = env.mount / "agent-harbor" / "transcripts" / "2026"
    env.svc.submit(str(a), str(out))
    assert run_one(env)["status"] == "done"
    assert (out / "voz.done").exists() and calls  # every HomeData step went through homedata_io
    assert all(t > 0 for t in calls)


def test_homedata_down_fails_closed_without_writing_the_internal_disk(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harbor.transcribe.service.mlx_available", lambda: (True, "ok"))
    from agent_harbor.volume_guard import VolumeUnavailable

    def bad_guard():
        raise VolumeUnavailable("volume at /Volumes/HomeData has UUID X")

    e = Env(tmp_path, hd_guard=bad_guard)
    a = e.audio("voz.ogg", where="homedata")
    out = e.mount / "agent-harbor" / "t"
    e.svc.submit(str(a), str(out))
    j = run_one(e)
    assert (
        j["status"] == "failed"
        and "drive not responding" in j["reason"]
        and "error file not written" in j["reason"]
    )
    assert not out.exists() and not e.engine.calls
    assert e.svc.health()["drive"] == "not responding"
    e.store.close()


def test_hung_drive_times_out(tmp_path):
    cfg = TranscribeConfig(home=tmp_path / "h", homedata_mount=tmp_path / "HD", homedata_timeout_s=0.2)
    (tmp_path / "HD" / "agent-harbor").mkdir(parents=True)
    st = Storage(cfg, HomeData(cfg.homedata_mount, "U", timeout_s=0.2, guard=lambda: None))
    ev = threading.Event()
    with pytest.raises(Exception, match="drive not responding"):
        st._hd(lambda: ev.wait(5), timeout=0.2)
    ev.set()


def test_path_policy(tmp_path):
    cfg = TranscribeConfig(home=tmp_path / "h", homedata_mount=tmp_path / "HD")
    st = Storage(cfg, HomeData(cfg.homedata_mount, "U", guard=lambda: None))
    assert st.root_of(tmp_path / "h" / "tmp" / "a.ogg") == tmp_path / "h" / "tmp"
    assert st.root_of(tmp_path / "HD" / "agent-harbor" / "x" / "a.ogg") == tmp_path / "HD" / "agent-harbor"
    for bad in (
        tmp_path / "h" / "data" / "agent.sqlite",
        tmp_path / "h" / "config" / "secrets.env",
        tmp_path / "HD" / "Projects" / "a.ogg",
        tmp_path / "h" / "tmpx" / "a.ogg",
    ):
        with pytest.raises(PathRefused):
            st.root_of(bad)


# ---- readiness, health, API ----------------------------------------------------------------------------


def test_not_ready_without_mlx_model_or_ffmpeg_and_jobs_refused(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setattr(
        "agent_harbor.transcribe.service.mlx_available", lambda: (False, "mlx is not installed")
    )
    shutil.rmtree(e.cfg.model_cache)
    e.svc.find_tool = lambda n: None
    h = e.svc.health()
    assert h["ok"] is True and h["ready"] is False
    assert any("mlx" in r for r in h["not_ready"]) and any("ffmpeg" in r for r in h["not_ready"])
    assert any("fetch-model" in r for r in h["not_ready"])
    with pytest.raises(NotReady) as ex:
        e.svc.submit(str(e.audio()), str(e.home / "tmp" / "o"))
    assert ex.value.status == 503
    e.store.close()


def test_real_mlx_available_reports_missing_extra_in_the_dev_venv():
    ok, why = engine_mod.mlx_available()
    if ok:  # pragma: no cover - only in a venv with the transcribe extra
        pytest.skip("mlx installed here")
    assert "transcribe" in why


def test_api_auth_submit_get_and_health(env):
    from fastapi.testclient import TestClient

    tok = ensure_token(env.home / "config" / "transcribe.token")
    assert (env.home / "config" / "transcribe.token").stat().st_mode & 0o077 == 0
    assert ensure_token(env.home / "config" / "transcribe.token") == tok  # stable across restarts
    c = TestClient(create_app(env.svc, tok))
    h = c.get("/v1/health").json()
    assert h["ok"] is True and h["ready"] is True and h["busy"] is False and h["service"] == "transcribe-svc"
    body = {"audio": str(env.audio()), "out_dir": str(env.home / "tmp" / "o")}
    assert c.post("/v1/jobs", json=body).status_code == 401
    assert c.post("/v1/jobs", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    auth = {"Authorization": f"Bearer {tok}"}
    r = c.post("/v1/jobs", json=body, headers=auth)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    jid = r.json()["id"]
    assert c.get(f"/v1/jobs/{jid}").status_code == 401
    assert c.get(f"/v1/jobs/{jid}", headers=auth).json()["status"] == "queued"
    assert c.get("/v1/jobs/nope", headers=auth).status_code == 404
    assert c.post("/v1/jobs", json={**body, "audio": "/etc/hosts"}, headers=auth).status_code == 422
    env.svc.tick()
    assert c.get(f"/v1/jobs/{jid}", headers=auth).json()["status"] == "done"
    assert '"busy":false' in c.get("/v1/health").text.replace(" ", "")  # selfheal busy_ greps this


def test_health_says_busy_while_a_job_runs(env):
    gate = threading.Event()
    seen = {}

    def slow_run(audio_f32, model_dir, options, timeout):
        seen["health"] = env.svc.health()
        gate.wait(5)
        return FakeEngine().run(audio_f32, model_dir, options, timeout)

    env.engine.run = slow_run
    env.svc.submit(str(env.audio()), str(env.home / "tmp" / "o"))
    t = threading.Thread(target=env.svc.tick)
    t.start()
    for _ in range(200):
        if "health" in seen:
            break
        time.sleep(0.01)
    gate.set()
    t.join(5)
    assert seen["health"]["busy"] is True and seen["health"]["state"] == "running"
    assert env.svc.health()["busy"] is False


# ---- the real MLX child process with fake mlx packages -------------------------------------------------


def child_engine(tmp_path, fake_mlx, **kw) -> ChildEngine:
    cfg = TranscribeConfig(home=tmp_path, child_start_timeout_s=30, **kw)
    return ChildEngine(cfg, env=fake_mlx["env"])


def test_child_runs_a_job_offline_with_memory_limits_and_clears_the_cache(tmp_path, fake_mlx):
    eng = child_engine(tmp_path, fake_mlx)
    raw = tmp_path / "a.f32"
    raw.write_bytes(b"\0" * 32)
    try:
        ans = eng.run(raw, tmp_path / "model", {"language": "es", "word_timestamps": True}, timeout=30)
        assert eng.loaded and eng.mlx_version == "0.0-fake"
        assert ans["ok"] and ans["peak_mb"] == 1500
        r = ans["result"]
        assert (
            r["text"] == "hola mundo"
            and r["language"] == "es"
            and r["segments"][0]["words"][0]["word"] == " hola"
        )
        assert r["segments"][1]["text"] == "mundo"
        ans2 = eng.run(raw, tmp_path / "model", {}, timeout=30)  # same child reused (model loaded once)
        assert ans2["ok"]
    finally:
        eng.stop()
    log = [json.loads(ln) for ln in fake_mlx["log"].read_text().splitlines()]
    assert ["set_memory_limit", 3584 * 1024 * 1024] in log and ["set_cache_limit", 256 * 1024 * 1024] in log
    assert [x[0] for x in log].count("clear_cache") == 2  # after every job
    assert not eng.loaded


def test_child_timeout_kills_it_and_the_next_job_starts_a_new_one(tmp_path, fake_mlx):
    eng = child_engine(tmp_path, fake_mlx)
    raw = tmp_path / "a.f32"
    raw.write_bytes(b"\0" * 32)
    try:
        fake_mlx["mode"].write_text("sleep")
        eng.start()
        pid = eng.pid
        t0 = time.monotonic()
        with pytest.raises(EngineTimeout):
            eng.run(raw, tmp_path / "m", {}, timeout=1.0)
        assert time.monotonic() - t0 < 10 and not eng.loaded
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        fake_mlx["mode"].write_text("ok")
        assert eng.run(raw, tmp_path / "m", {}, timeout=30)["ok"] and eng.pid != pid
    finally:
        eng.stop()


def test_child_crash_and_error_are_engine_errors(tmp_path, fake_mlx):
    eng = child_engine(tmp_path, fake_mlx)
    raw = tmp_path / "a.f32"
    raw.write_bytes(b"\0" * 32)
    try:
        fake_mlx["mode"].write_text("error")
        with pytest.raises(EngineError, match="bad audio"):
            eng.run(raw, tmp_path / "m", {}, timeout=30)
        assert eng.loaded  # a failed file does not cost the loaded model
        fake_mlx["mode"].write_text("crash")
        with pytest.raises(EngineError, match="exited"):
            eng.run(raw, tmp_path / "m", {}, timeout=30)
        assert not eng.loaded
    finally:
        eng.stop()


def test_child_without_mlx_reports_not_importable(tmp_path):
    env = {"PYTHONPATH": str(ROOT / "src")}  # no fake packages: the dev venv has no mlx
    eng = ChildEngine(TranscribeConfig(home=tmp_path, child_start_timeout_s=30), env=env)
    if engine_mod.mlx_available()[0]:  # pragma: no cover
        pytest.skip("mlx installed here")
    with pytest.raises(EngineError, match="not importable"):
        eng.start()
    assert not eng.loaded


def test_idle_unload_stops_the_child(tmp_path, fake_mlx):
    eng = child_engine(tmp_path, fake_mlx, idle_unload_s=600)
    try:
        eng.start()
        assert not eng.maybe_unload(now=eng.last_used + 599) and eng.loaded
        assert eng.maybe_unload(now=eng.last_used + 600) and not eng.loaded
    finally:
        eng.stop()


def test_model_path_needs_config_and_weights(tmp_path):
    cfg = TranscribeConfig(home=tmp_path)
    assert engine_mod.model_path(cfg, "large-v3-turbo") is None
    snap = make_model(cfg)
    assert engine_mod.model_path(cfg, "large-v3-turbo") == snap
    (snap / "weights.safetensors").unlink()
    assert engine_mod.model_path(cfg, "large-v3-turbo") is None
    assert engine_mod.model_path(cfg, "unknown") is None


# ---- real ffmpeg (skipped when not installed) -------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg not installed")
def test_real_ffmpeg_probe_and_decode(tmp_path):
    from agent_harbor.transcribe import audio

    wav = tmp_path / "tone.wav"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-ar",
            "44100",
            str(wav),
        ],
        check=True,
        timeout=30,
    )
    assert abs(audio.probe_duration(wav, 10) - 2.0) < 0.1
    raw = tmp_path / "a.f32"
    assert abs(audio.decode_f32(wav, raw, 30) - 2.0) < 0.1 and raw.stat().st_size == 2 * 16000 * 4
    (tmp_path / "junk.ogg").write_bytes(b"not audio")
    with pytest.raises(AudioError):
        audio.probe_duration(tmp_path / "junk.ogg", 10)
    with pytest.raises(AudioError):
        audio.decode_f32(tmp_path / "junk.ogg", tmp_path / "j.f32", 10)
    assert not (tmp_path / "j.f32").exists()


# ---- packaging -----------------------------------------------------------------------------------------


def test_mlx_whisper_is_only_an_optional_extra():
    py = (ROOT / "pyproject.toml").read_text()
    deps = py.split("dependencies = [", 1)[1].split("]", 1)[0]
    assert "mlx" not in deps
    assert re.search(r'\[project\.optional-dependencies\]\ntranscribe = \[\n\s+"mlx-whisper', py)


def test_cli_help_and_check_without_mlx(tmp_path):
    r = subprocess.run(
        [sys.executable, "-m", "agent_harbor.transcribe", "check"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "HARBOR_HOME": str(tmp_path)},
    )
    if engine_mod.mlx_available()[0]:  # pragma: no cover
        pytest.skip("mlx installed here")
    assert r.returncode == 1 and "FAIL  mlx-whisper importable" in r.stdout and "run fetch-model" in r.stdout
    assert (tmp_path / "data" / "transcribe.sqlite").exists()


def test_cli_client_without_token_says_so(tmp_path):
    r = subprocess.run(
        [sys.executable, "-m", "agent_harbor.transcribe", "transcribe", "/x.ogg", "/o"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "HARBOR_HOME": str(tmp_path)},
    )
    assert r.returncode == 2 and "no token" in r.stderr


