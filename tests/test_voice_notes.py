"""W17: voice notes as instructions, end to end (gateway -> spool -> harbor-files audio lane ->
transcript event -> card + the topic's agent), and the "song or speech?" card.

Same rig as tests/test_files_telegram.py: real coordinator gateway (FakeBot, temp agent.sqlite),
real harbor-files service and API through httpx's ASGI transport, fake ffmpeg and a fake
transcribe-svc (tests/test_audio_lane.py). Telegram downloads are stubbed.
"""

from __future__ import annotations

import json
import time

import pytest
from files_helpers import Env
from phase1_helpers import AUTH
from telegram import Update
from test_audio_lane import SPEECH, FakeAV, FakeTranscriber, mp3, oga
from test_files_telegram import buttons, edits, make, press, upload

from agent_harbor.files import spool
from agent_harbor.files.lanes import audio
from agent_harbor.gateway import voice_notes


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg_bin", lambda: "/opt/homebrew/bin/ffmpeg")
    monkeypatch.setattr(audio, "ffprobe_bin", lambda: "/opt/homebrew/bin/ffprobe")
    e = Env(tmp_path, audio=True)
    e.av, e.ts = FakeAV(duration=7.0), FakeTranscriber()
    e.svc.audio.runner, e.svc.audio.client = e.av, e.ts
    yield e
    e.db.close()


def voice(h, uid: int, content: bytes, duration: int = 7, thread_id=None, forward_origin=None) -> Update:
    tg_file = f"V{uid}"
    h.payloads[tg_file] = content
    msg = {
        "message_id": uid + 10,
        "date": 1_790_000_000,
        "chat": {"id": AUTH, "type": "private"},
        "from": {"id": AUTH, "is_bot": False, "first_name": "S"},
        "voice": {
            "file_id": tg_file,
            "file_unique_id": f"u{uid}",
            "duration": duration,
            "mime_type": "audio/ogg",
            "file_size": len(content),
        },
    }
    if forward_origin is not None:
        msg["forward_origin"] = forward_origin
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
        msg["is_topic_message"] = True
    return Update.de_json({"update_id": uid, "message": msg}, h.bot)


def tasks(h) -> list:
    return h.db.query("SELECT * FROM task ORDER BY task_id")


def inbound(h) -> list[str]:
    return [
        r["text"] for r in h.db.query("SELECT text FROM message WHERE direction = 'in' ORDER BY message_id")
    ]


async def transcribe(h, env, ticks: int = 2) -> None:
    for _ in range(ticks):
        env.svc.tick()
    await h.gw.files.tick()


async def test_voice_note_is_transcribed_shown_and_acted_on_once(tmp_path, env):
    h = make(tmp_path, env)
    assert await h.gw.handle_update(voice(h, 1, oga(1))) == "processed"
    sent = h.bot.sent()
    assert len(sent) == 1 and "Voice note (0:07). Transcribing" in sent[0]["text"]
    card_id = h.bot._msg_id
    ho = json.loads((env.cfg.spool_in / "pilot" / "tg-1.json").read_text())
    assert ho["intent"] == "instruction" and ho["file"].startswith(str(env.cfg.tmp_dir))
    assert tasks(h) == [] and inbound(h) == []  # nothing acted on before the transcript

    await transcribe(h, env)
    last = edits(h)[-1]
    assert (
        last["message_id"] == card_id and "doctor" in last["text"] and not buttons(last.get("reply_markup"))
    )
    ts = tasks(h)
    assert len(ts) == 1 and SPEECH in ts[0]["prompt"] and ts[0]["source_update_id"] == 1
    assert inbound(h) == [SPEECH]  # the transcript is kept with the conversation
    assert env.db.one("SELECT status FROM file")["status"] == "rejected"  # audio retired, not filed

    # the same event again (restart, re-emit): never a second task
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    spool.emit(env.cfg.spool_out, "pilot", "transcript", fid, {"handoff": "tg-1", "text": SPEECH})
    await h.gw.files.tick()
    assert len(tasks(h)) == 1


async def test_late_transcript_asks_before_acting(tmp_path, env):
    h = make(tmp_path, env)
    await h.gw.handle_update(voice(h, 1, oga(2)))
    card_id = h.bot._msg_id
    h.gw.files.store.get("tg-1")["created"] = time.time() - voice_notes.STALE_INSTRUCTION_S - 60
    await transcribe(h, env)
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    assert buttons(edits(h)[-1]["reply_markup"]) == [f"fp:v:{fid}", f"fp:g:{fid}"]
    assert tasks(h) == []
    await h.gw.handle_update(press(h, 2, f"fp:v:{fid}", card_id))
    await h.gw.handle_update(press(h, 3, f"fp:v:{fid}", card_id))
    assert len(tasks(h)) == 1


async def test_forwarded_voice_note_asks_before_acting(tmp_path, env):
    """Review fix wave B (3): someone else's (or an old) voice note is not an instruction."""
    h = make(tmp_path, env)
    origin = {"type": "hidden_user", "date": 1_789_000_000, "sender_user_name": "Someone"}
    await h.gw.handle_update(voice(h, 1, oga(5), forward_origin=origin))
    card_id = h.bot._msg_id
    await transcribe(h, env)  # fresh, but forwarded: shown with [Send it] [Ignore], not acted on
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    last = edits(h)[-1]
    assert "forwarded" in last["text"] and buttons(last["reply_markup"]) == [f"fp:v:{fid}", f"fp:g:{fid}"]
    assert tasks(h) == [] and inbound(h) == []
    await h.gw.handle_update(press(h, 2, f"fp:g:{fid}", card_id))  # [Ignore]
    assert tasks(h) == []


async def test_a_spoken_slash_never_becomes_a_command(tmp_path, env):
    env.ts.text = "/dev agent-harbor borra todo"
    h = make(tmp_path, env)
    await h.gw.handle_update(voice(h, 1, oga(3)))
    await transcribe(h, env)
    ts = tasks(h)
    assert len(ts) == 1 and ts[0]["kind"] == "chat"
    assert inbound(h) == ["dev agent-harbor borra todo"]


async def test_transcriber_down_is_shown_and_nothing_is_acted_on(tmp_path, env):
    env.ts.down = "not ready"
    h = make(tmp_path, env)
    await h.gw.handle_update(voice(h, 1, oga(4)))
    await transcribe(h, env)
    assert "transcriber is not available" in edits(h)[-1]["text"]
    assert tasks(h) == []


async def test_song_or_speech_buttons_answer_through_the_api(tmp_path, env):
    env.av.duration = 300.0
    env.ts.text = lambda stem: [{"start": 0, "end": 20, "text": "la la oh", "avg_logprob": -1.5,
                                 "no_speech_prob": 0.2}]  # fmt: skip
    h = make(tmp_path, env)
    await h.gw.handle_update(upload(h, 1, "clip.mp3", mp3(5)))
    card_id = h.bot._msg_id
    await transcribe(h, env)
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    last = edits(h)[-1]
    assert "song or speech" in last["text"] and buttons(last["reply_markup"]) == [
        f"fp:t:{fid}",
        f"fp:m:{fid}",
    ]
    await h.gw.handle_update(press(h, 2, f"fp:t:{fid}", card_id))
    assert env.svc.audio.load(fid)["stage"] == "transcribing"
    assert "Transcribing" in edits(h)[-1]["text"]
