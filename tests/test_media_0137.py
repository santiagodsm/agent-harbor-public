"""Task 0137 (WP8, CHAT_EXPERIENCE_DESIGN 6.1-6.3): photo chat turns, Whisper active hours, and
voice-note replies with `say`.

Photo and voice end to end use the W10/W17 rigs (real gateway with a FakeBot, real harbor-files
service through httpx's ASGI transport, fake transcriber). `sips`, `say` and `ffmpeg` are mocked
except in the one real-`sips` test (skipped when /usr/bin/sips is missing).
"""

from __future__ import annotations

import json
import struct
import sys
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from files_helpers import Env
from phase1_helpers import AUTH, msg_update
from telegram import Update
from test_audio_lane import FakeAV, FakeTranscriber, oga
from test_files_telegram import FilesBot, make

from agent_harbor.awareness import switches as SW
from agent_harbor.files.lanes import audio
from agent_harbor.gateway import photo_chat, voice_reply
from agent_harbor.transcribe import speak
from agent_harbor.transcribe.settings import TranscribeConfig
from agent_harbor.transcribe.warm import ACTIVE_IDLE_S, WarmKeeper
from agent_harbor.worker import attachments

JPEG = b"\xff\xd8\xff\xe0" + b"fake jpeg body" * 50 + b"\xff\xd9"


@pytest.fixture
def media_on(tmp_path, _awareness_switches_legacy):
    """The conftest switch file turns every night switch off; this suite turns its three on."""
    data = json.loads(_awareness_switches_legacy.read_text())
    for k in ("photo_chat", "voice_replies", "whisper_active_hours"):
        data.pop(k, None)
    p = tmp_path / "aw-media.json"
    p.write_text(json.dumps(data))
    SW.set_path(p)
    yield p
    SW.set_path(_awareness_switches_legacy)


def switch_off(path: Path, key: str) -> None:
    d = json.loads(path.read_text())
    d[key] = False
    path.write_text(json.dumps(d))
    SW.set_path(path)  # fresh reader (the mtime cache may not see a same-second write)


class MediaBot(FilesBot):
    """Also accepts sendVoice."""

    async def _post(self, endpoint, data=None, **kwargs):
        if endpoint == "sendVoice":
            self.calls.append((endpoint, dict(data or {})))
            self._msg_id += 1
            return {
                "message_id": self._msg_id,
                "date": 0,
                "chat": {"id": data["chat_id"], "type": "private"},
                "voice": {"file_id": "v", "file_unique_id": "v", "duration": 2},
            }
        return await super()._post(endpoint, data, **kwargs)


def media_make(tmp_path, env):
    h = make(tmp_path, env)
    h.bot = MediaBot()
    h.gw.bot = h.bot
    return h


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg_bin", lambda: "/opt/homebrew/bin/ffmpeg")
    monkeypatch.setattr(audio, "ffprobe_bin", lambda: "/opt/homebrew/bin/ffprobe")
    e = Env(tmp_path, audio=True)
    e.av, e.ts = FakeAV(duration=7.0), FakeTranscriber()
    e.svc.audio.runner, e.svc.audio.client = e.av, e.ts
    yield e
    e.db.close()


@pytest.fixture
def fake_stage(monkeypatch):
    """photo_chat.stage with fixed dimensions (the real one is a plain copy too)."""

    def stage(src, dest_dir, size=None, name="photo.jpg"):
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / name
        out.write_bytes(Path(src).read_bytes())
        return {
            "kind": "photo",
            "path": str(out),
            "mime": "image/jpeg",
            "width": 1568,
            "height": 1176,
            "name": name,
        }

    monkeypatch.setattr(photo_chat, "stage", stage)


def photo(h, uid: int, caption=None, thread_id=None) -> Update:
    tg_file = f"P{uid}"
    h.payloads[tg_file] = JPEG
    msg = {
        "message_id": uid + 10,
        "date": 1_790_000_000,
        "chat": {"id": AUTH, "type": "private"},
        "from": {"id": AUTH, "is_bot": False, "first_name": "S"},
        "photo": [
            {
                "file_id": f"small{uid}",
                "file_unique_id": f"s{uid}",
                "width": 90,
                "height": 67,
                "file_size": 900,
            },
            {
                "file_id": tg_file,
                "file_unique_id": f"u{uid}",
                "width": 2560,
                "height": 1920,
                "file_size": len(JPEG),
            },
        ],
    }
    if caption:
        msg["caption"] = caption
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
        msg["is_topic_message"] = True
    return Update.de_json({"update_id": uid, "message": msg}, h.bot)


def tasks(h) -> list:
    return h.db.query("SELECT * FROM task ORDER BY task_id")


def handoff(env, uid: int) -> dict:
    return json.loads((env.cfg.spool_in / "pilot" / f"tg-{uid}.json").read_text())


# ---- 6.1 photos -----------------------------------------------------------------------------------


async def test_photo_outside_files_is_filed_and_becomes_a_chat_turn(tmp_path, env, media_on, fake_stage):
    h = make(tmp_path, env)
    assert await h.gw.handle_update(photo(h, 1, caption="¿Qué planta es esta?")) == "processed"
    # filed exactly as before: the hand-off is in the spool and the file card went out
    ho = handoff(env, 1)
    assert ho["source"]["caption"] == "¿Qué planta es esta?"
    assert any("photo-" in s["text"] for s in h.bot.sent())
    ts = tasks(h)
    assert len(ts) == 1 and ts[0]["kind"] == "chat"
    prompt = ts[0]["prompt"]
    assert prompt.startswith(photo_chat.MARKER_PREFIX) and prompt.endswith("¿Qué planta es esta?")
    staged = Path(prompt[len(photo_chat.MARKER_PREFIX) : prompt.index("]]")])
    assert staged.is_file() and staged.parent == h.cfg.home / "staging" / "chat" / "u1"
    msg = h.db.one("SELECT * FROM message WHERE task_id=? AND direction='in'", (ts[0]["task_id"],))
    assert msg["text"] == "¿Qué planta es esta?"  # the stored message is what he wrote
    att = json.loads(msg["attachment_json"])
    assert att["kind"] == "photo" and att["path"] == str(staged) and att["width"] == 1568
    # replay after a crash: no second turn, no second card
    await h.gw.files.on_upload(photo(h, 1, caption="¿Qué planta es esta?"))
    assert len(tasks(h)) == 1


async def test_photo_without_caption_is_a_photo_turn(tmp_path, env, media_on, fake_stage):
    h = make(tmp_path, env)
    await h.gw.handle_update(photo(h, 2))
    (t,) = tasks(h)
    assert t["prompt"].endswith("\n\n(photo)")


@pytest.mark.parametrize(
    "key,name", [("files", "Files"), ("alerts", "Alerts & Approvals"), ("project:sandbox", "sandbox")]
)
async def test_photo_in_file_only_topics_is_only_filed(tmp_path, env, media_on, fake_stage, key, name):
    h = make(tmp_path, env)
    h.db.save_topic(AUTH, key, 77, name, None)
    await h.gw.handle_update(photo(h, 3, caption="guárdala", thread_id=77))
    assert str(handoff(env, 3)["source"]["topic_id"]) == "77"
    assert tasks(h) == []


async def test_photo_chat_switch_off_is_todays_behaviour(tmp_path, env, media_on, fake_stage):
    switch_off(media_on, "photo_chat")
    h = make(tmp_path, env)
    await h.gw.handle_update(photo(h, 4, caption="hola"))
    assert handoff(env, 4) and tasks(h) == []


async def test_a_document_is_never_a_chat_turn(tmp_path, env, media_on, fake_stage):
    from test_files_telegram import upload

    h = make(tmp_path, env)
    await h.gw.handle_update(upload(h, 5, "scan.jpg", JPEG, caption="file it"))
    assert tasks(h) == []


async def test_staging_failure_still_files_and_still_asks(tmp_path, env, media_on, monkeypatch):
    monkeypatch.setattr(photo_chat, "stage", lambda *a, **k: None)
    h = make(tmp_path, env)
    await h.gw.handle_update(photo(h, 6, caption="mira"))
    assert handoff(env, 6)
    (t,) = tasks(h)
    assert "could not be prepared" in t["prompt"] and photo_chat.MARKER_PREFIX not in t["prompt"]


def test_stage_is_a_plain_copy_with_telegrams_size(tmp_path):
    src = tmp_path / "in.jpg"
    src.write_bytes(JPEG)
    att = photo_chat.stage(src, tmp_path / "u9", SimpleNamespace(width=2560, height=1920))
    assert att["width"] == 2560 and att["height"] == 1920 and Path(att["path"]).read_bytes() == JPEG
    assert photo_chat.stage(tmp_path / "missing.jpg", tmp_path / "u10") is None


def test_coordinator_side_never_spawns_for_media():
    """CLAUDE.md Rule 1: sips, say and ffmpeg run on the worker / in transcribe-svc."""
    import ast

    for mod in (photo_chat, voice_reply):
        tree = ast.parse(Path(mod.__file__).read_text())
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert "subprocess" not in names, mod.__name__


def test_worker_downscale_uses_sips_then_falls_back_to_a_copy(tmp_path):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(JPEG)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    src = tmp_path / "in.jpg"
    src.write_bytes(JPEG)
    assert attachments.downscale(src, tmp_path / "o" / "a.jpg", run=run)
    assert calls[0][:3] == [attachments.SIPS, "-Z", "1568"] and "jpeg" in calls[0]

    def broken(cmd, **kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="bad")

    out = tmp_path / "o" / "b.jpg"
    assert attachments.downscale(src, out, run=broken) and out.read_bytes() == JPEG


def _png(w: int, h: int) -> bytes:
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path(attachments.SIPS).exists(), reason="needs /usr/bin/sips"
)
def test_worker_downscale_with_real_sips(tmp_path):
    src = tmp_path / "big.png"
    src.write_bytes(_png(2000, 1000))
    out = tmp_path / "o" / "p.jpg"
    assert attachments.downscale(src, out)
    data = out.read_bytes()
    assert data[:2] == b"\xff\xd8"
    # JPEG SOF0/SOF2 frame header: height, width after the marker
    import re as _re

    m = _re.search(rb"\xff[\xc0\xc2]..\x08(..)(..)", data, _re.S)
    assert m and (int.from_bytes(m.group(2), "big"), int.from_bytes(m.group(1), "big")) == (1568, 784)


def test_prune_removes_only_old_turn_folders(tmp_path):
    root = photo_chat.staging_root(tmp_path)
    old, new = root / "u1", root / "u2"
    for d in (old, new):
        d.mkdir(parents=True)
        (d / "photo.jpg").write_bytes(JPEG)
    import os

    os.utime(old, (1, 1))
    assert photo_chat.prune(tmp_path) == 1
    assert not old.exists() and new.exists()


# ---- worker side ----------------------------------------------------------------------------------


def _staged(tmp_path, uid=7) -> Path:
    p = tmp_path / "agent-harbor" / "staging" / "chat" / f"u{uid}" / "photo.jpg"
    p.parent.mkdir(parents=True)
    p.write_bytes(JPEG)
    return p


def test_worker_copies_the_photo_and_rewrites_the_marker(tmp_path):
    p = _staged(tmp_path)
    cwd = tmp_path / "conv"
    cwd.mkdir()
    task = {"prompt": f"{photo_chat.marker(p)}\n\n¿Qué es?", "conversation_id": 1}
    out = attachments.prepare(task, cwd)
    assert (
        out["prompt"]
        == "Owner attached a photo: Read ./attachments/u7-photo.jpg (use the Read tool to see it)"
        " before answering.\n\n¿Qué es?"
    )
    assert (cwd / "attachments" / "u7-photo.jpg").read_bytes() == JPEG
    assert task["prompt"].startswith("[[")  # the lease dict itself is not changed
    plain = {"prompt": "hola"}
    assert attachments.prepare(plain, cwd) is plain


@pytest.mark.parametrize(
    "bad", ["/etc/passwd", "/tmp/staging/chat/u1/../../x.jpg", "relative/staging/chat/u1/p.jpg"]
)
def test_worker_refuses_paths_outside_the_staging_dir(tmp_path, bad):
    cwd = tmp_path / "c"
    cwd.mkdir()
    out = attachments.prepare({"prompt": f"[[harbor-attachment:photo:{bad}]]\n\nx"}, cwd)
    assert "not available on this machine" in out["prompt"] and not (cwd / "attachments").exists()


def test_missing_photo_on_another_machine_is_a_note(tmp_path):
    cwd = tmp_path / "c"
    cwd.mkdir()
    gone = "/Users/miniowner/agent-harbor/staging/chat/u99/photo.jpg"
    out = attachments.prepare({"prompt": f"[[harbor-attachment:photo:{gone}]]\n\nx"}, cwd)
    assert "not available on this machine" in out["prompt"]


def test_fast_path_image_block(tmp_path):
    p = _staged(tmp_path, 8)
    blocks, text = attachments.image_blocks(f"{photo_chat.marker(p)}\n\n¿Qué es?")
    assert text == "¿Qué es?"
    assert blocks[0]["type"] == "image" and blocks[0]["source"]["media_type"] == "image/jpeg"
    import base64

    assert base64.b64decode(blocks[0]["source"]["data"]) == JPEG


# ---- 6.2 Whisper active hours ----------------------------------------------------------------------


class Eng:
    def __init__(self, idle_s: float, clock):
        self.loaded = True
        self.pid = 4242
        self.last_used = clock() - idle_s
        self.stopped = 0

    def stop(self):
        self.stopped += 1
        self.loaded = False


GOOD = {"pressure": 1, "free_mb": 11_000.0, "swap_mb": 0.0}


def keeper(tmp_path, hour=12, mem=None, ollama=None, media=None, switch=True, rss=None):
    t = [1000.0]
    cfg = TranscribeConfig(home=tmp_path)

    def fetch(url, timeout):
        if "11434" in url:
            if isinstance(ollama, Exception):
                raise ollama
            return {"models": ollama or []}
        if isinstance(media, Exception):
            raise media
        return media or {"current_job": None, "queue_depth": 0}

    k = WarmKeeper(
        cfg,
        memory=lambda: dict(mem or GOOD),
        fetch=fetch,
        rss=rss or (lambda pid: 2300),
        clock=lambda: t[0],
        local_now=lambda: datetime(2026, 11, 16, hour, 30),
        switch_on=lambda: switch,
    )
    return k, t


def test_active_hours_keep_the_model_4h_outside_10min(tmp_path):
    k, t = keeper(tmp_path, hour=12)
    e = Eng(3600, lambda: t[0])
    assert k.idle_limit() == ACTIVE_IDLE_S and k.tick(e) is None and e.loaded
    e.last_used = t[0] - ACTIVE_IDLE_S
    assert "idle" in k.tick(e) and not e.loaded
    for hour in (6, 23):
        k, t2 = keeper(tmp_path, hour=hour)
        e = Eng(700, lambda t2=t2: t2[0])
        assert k.idle_limit() == 600 and "idle" in k.tick(e)


def test_switch_off_is_the_old_10_minutes(tmp_path):
    k, t = keeper(tmp_path, hour=12, switch=False)
    e = Eng(601, lambda: t[0])
    assert k.idle_limit() == 600 and k.tick(e) is not None


@pytest.mark.parametrize(
    "kw,why",
    [
        ({"mem": {**GOOD, "pressure": 2}}, "memory pressure level 2"),
        ({"mem": {**GOOD, "free_mb": 4000.0}}, "free memory 4000 MB"),
        ({"mem": {**GOOD, "swap_mb": 900.0}}, "swap 900 MB"),
        ({"mem": {**GOOD, "free_mb": None}}, "memory probe failed"),
        ({"ollama": [{"name": "qwen3:1.7b", "size": 1_400_000_000}]}, "Ollama has a model loaded"),
        ({"ollama": TimeoutError("slow")}, "Ollama status unreadable"),
        ({"media": {"current_job": "x", "queue_depth": 1}}, "MediaApp is transcribing"),
    ],
)
def test_guards_unload_at_once_under_pressure_or_neighbour_load(tmp_path, kw, why):
    k, t = keeper(tmp_path, hour=12, **kw)
    e = Eng(30, lambda: t[0])
    got = k.tick(e)
    assert got is not None and got.startswith(why) and e.stopped == 1


def test_guard_runs_every_60s_and_neighbours_down_count_as_free(tmp_path):
    calls = []
    k, t = keeper(tmp_path, hour=12, ollama=ConnectionRefusedError(), media=ConnectionRefusedError())
    k.memory = lambda: calls.append(1) or dict(GOOD)
    e = Eng(30, lambda: t[0])
    assert k.tick(e) is None and k.tick(e) is None and len(calls) == 1
    t[0] += 60
    assert k.tick(e) is None and len(calls) == 2 and e.loaded


def test_rss_logged_and_first_one_kept(tmp_path, caplog):
    k, t = keeper(tmp_path)
    e = Eng(0, lambda: t[0])
    with caplog.at_level("INFO"):
        assert k.after_job(e, peak_mb=1900) == 2300
    assert "RSS 2300 MB" in caplog.text and "first measurement" in caplog.text
    state = json.loads((tmp_path / "data" / "transcribe-warm.json").read_text())
    assert state["first_rss_mb"] == 2300 and state["peak_mb"] == 1900
    k2, _ = keeper(tmp_path, rss=lambda pid: 2500)
    assert k2.first_rss_mb == 2300 and k2.after_job(e) == 2500 and k2.first_rss_mb == 2300
    st = k2.status(e)
    assert st["active_now"] and st["guards"]["free_min_mb"] == 5120 and st["rss_mb"] == 2500


def test_service_tick_uses_the_keeper_and_health_shows_it(tmp_path):
    from agent_harbor.transcribe.service import TranscribeService

    class Store:
        def next_queued(self):
            return None

        def prune(self, days):
            pass

    k, t = keeper(tmp_path, hour=12)
    e = Eng(3600, lambda: t[0])
    svc = TranscribeService(TranscribeConfig(home=tmp_path), Store(), None, None, e, warm=k)
    svc.tick()
    assert e.loaded  # 1 h idle in active hours: kept
    k.memory = lambda: {**GOOD, "pressure": 4}
    t[0] += 60  # the next guard check
    svc.tick()
    assert not e.loaded


# ---- 6.3 voice replies ----------------------------------------------------------------------------


def test_language_and_speech_text():
    assert voice_reply.detect_lang("Listo, ya quedó en tu calendario para mañana.") == "es"
    assert voice_reply.detect_lang("Done. It is on your calendar for tomorrow.") == "en"
    s = voice_reply.speech_text("**Listo** ✅\n- uno\n- [la liga](https://x.y/z) y https://a.b/c\n```code```")
    assert s == "Listo\nuno\nla liga y"


def test_synthesize_runs_say_then_ffmpeg_opus(tmp_path):
    cmds = []

    def run(cmd, **kw):
        cmds.append(cmd)
        out = Path(cmd[cmd.index("-o") + 1]) if cmd[0] == speak.SAY_BIN else Path(cmd[-1])
        out.write_bytes(b"x")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ogg = speak.synthesize("hola", "es", tmp_path / "v", run=run, ffmpeg="/opt/homebrew/bin/ffmpeg")
    assert cmds[0][:3] == [speak.SAY_BIN, "-v", "Paulina"] and "-f" in cmds[0]
    assert "libopus" in cmds[1] and "48000" in cmds[1] and ogg.name == "reply.ogg"
    speak.synthesize("hi", "en", tmp_path / "w", run=run, ffmpeg="/x/ffmpeg")
    assert cmds[2][2] == "Samantha"


def test_synthesize_failure_is_a_voice_error(tmp_path):
    def run(cmd, **kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="voice not found")

    with pytest.raises(speak.VoiceError, match="say exited 1"):
        speak.synthesize("hola", "es", tmp_path / "v", run=run, ffmpeg="/x/ffmpeg")


def fake_synth(text, lang, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / "reply.ogg"
    p.write_bytes(b"OggS" + lang.encode())
    return p


def test_speak_endpoint_needs_the_token_and_cleans_up(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agent_harbor.transcribe.api import create_app

    monkeypatch.setattr(speak, "synthesize", fake_synth)
    svc = SimpleNamespace(cfg=TranscribeConfig(home=tmp_path), health=lambda: {})
    tok = "t" * 40
    c = TestClient(create_app(svc, tok))
    assert c.post("/v1/speak", json={"text": "hola", "lang": "es"}).status_code == 401
    r = c.post("/v1/speak", json={"text": "hola", "lang": "es"}, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.content == b"OggSes" and r.headers["content-type"] == "audio/ogg"
    bad = c.post("/v1/speak", json={"text": "x", "lang": "fr"}, headers={"Authorization": f"Bearer {tok}"})
    assert bad.status_code == 422
    assert list((tmp_path / "tmp" / "speak").iterdir()) == []  # temp folders removed


async def fake_fetch(home, text, lang):
    return b"OggS" + lang.encode()


async def _voice_turn(h, env, monkeypatch):
    from test_voice_notes import transcribe, voice

    monkeypatch.setattr(voice_reply, "fetch_speech", fake_fetch)
    await h.gw.handle_update(voice(h, 1, oga(1)))
    await transcribe(h, env)
    (t,) = tasks(h)
    return t


def _complete(h, t, text):
    info = {
        "task_id": t["task_id"],
        "conversation_id": t["conversation_id"],
        "kind": "chat",
        "execution_id": None,
    }
    h.service.on_complete("mini-worker", info, True, text, None)


async def test_voice_note_gets_a_spoken_reply_after_the_text(tmp_path, env, media_on, monkeypatch):
    h = media_make(tmp_path, env)
    t = await _voice_turn(h, env, monkeypatch)
    msg = h.db.one("SELECT attachment_json FROM message WHERE task_id=? AND direction='in'", (t["task_id"],))
    assert json.loads(msg["attachment_json"]) == {"kind": "voice_note"}
    _complete(h, t, "Listo, ya quedó **apuntado** para mañana.")
    rows = h.db.query("SELECT * FROM outbound_message WHERE task_id=? ORDER BY id", (t["task_id"],))
    assert [r["kind"] for r in rows][-2:] == ["agent:mini-worker", "voice"]
    assert rows[-1]["text"] == "Listo, ya quedó apuntado para mañana." and rows[-1]["conversation_id"] is None
    await h.gw.flush_outbox()
    names = [e for e, _ in h.bot.calls]
    text_at = next(
        i for i, (e, d) in enumerate(h.bot.calls) if e == "sendMessage" and "apuntado" in d["text"]
    )
    assert names.index("sendVoice") > text_at  # the text reply first, then the voice note
    voice_call = next(d for e, d in h.bot.calls if e == "sendVoice")
    assert voice_call["chat_id"] == AUTH
    v = h.db.one("SELECT * FROM outbound_message WHERE kind='voice'")
    assert v["status"] == "sent"
    # the history got the text reply once, never the voice copy
    outs = [r["text"] for r in h.db.query("SELECT text FROM message WHERE direction='out'")]
    assert sum("apuntado" in o for o in outs) == 1


async def test_no_voice_reply_for_typed_text_long_answers_or_switch_off(tmp_path, env, media_on, monkeypatch):
    h = media_make(tmp_path, env)
    t = await _voice_turn(h, env, monkeypatch)
    _complete(h, t, "x " * 400)  # 800 chars: text only
    assert h.db.query("SELECT * FROM outbound_message WHERE kind='voice'") == []
    # a typed message never gets a voice note
    await h.gw.handle_update(msg_update(h.bot, 50, "hola"))
    t2 = tasks(h)[-1]
    assert t2["task_id"] != t["task_id"]
    _complete(h, t2, "Hola.")
    assert h.db.query("SELECT * FROM outbound_message WHERE kind='voice'") == []
    # switch off: nothing queued even for a voice turn
    switch_off(media_on, "voice_replies")
    assert voice_reply.maybe_enqueue(h.service, t["task_id"], "Sí.", AUTH, None) is None


async def test_fetch_speech_is_a_voice_error_when_the_service_is_down(tmp_path):
    (tmp_path / "config").mkdir()
    with pytest.raises(voice_reply.VoiceError, match="token missing"):
        await voice_reply.fetch_speech(tmp_path, "hola", "es")


async def test_tts_failure_marks_the_voice_row_failed_once(tmp_path, env, media_on, monkeypatch):
    h = media_make(tmp_path, env)
    t = await _voice_turn(h, env, monkeypatch)

    async def broken(home, text, lang):
        raise voice_reply.VoiceError("transcribe-svc speak 503: say exited 1")

    monkeypatch.setattr(voice_reply, "fetch_speech", broken)
    _complete(h, t, "Listo.")
    await h.gw.flush_outbox()
    v = h.db.one("SELECT * FROM outbound_message WHERE kind='voice'")
    assert v["status"] == "failed" and "say exited" in v["last_error"]
    assert not any(e == "sendVoice" for e, _ in h.bot.calls)
    assert h.db.one("SELECT status FROM outbound_message WHERE kind LIKE 'agent:%'")["status"] == "sent"
