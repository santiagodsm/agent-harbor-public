"""W10: the personal bot as a harbor-files caller (FP section 9, OPERATIONS 20).

End to end over the real pieces: the coordinator gateway (FakeBot, temp agent.sqlite), the real
harbor-files service and API (temp home, temp 'HomeData' mount, stub UUID guard) reached through
httpx's ASGI transport, and the spool between them. Telegram downloads are stubbed.
"""

from __future__ import annotations

import json

import httpx
import pytest
from files_helpers import TOKENS, Env
from phase1_helpers import AUTH, STRANGER, FakeBot, Harness
from telegram import Update

from agent_harbor.coordinator.files_client import FilesClient
from agent_harbor.coordinator.files_handoff import CardStore, FilesSettings, name_pattern
from agent_harbor.files import exit as fexit
from agent_harbor.files.api import create_app
from agent_harbor.files.callers import TokenRegistry
from agent_harbor.gateway.files_topic import parse_find, project_slug, render, rule_question

PDF = b"%PDF-1.4\n" + b"estado de cuenta chase\n" * 30
PILOT_TOKEN = TOKENS["tok-pilot"]


class FilesBot(FakeBot):
    """FakeBot that also accepts sendDocument (the [Send] button)."""

    async def _post(self, endpoint, data=None, **kwargs):
        if endpoint == "sendDocument":
            self.calls.append((endpoint, dict(data or {})))
            self._msg_id += 1
            return {"message_id": self._msg_id, "date": 0, "chat": {"id": data["chat_id"], "type": "private"}}
        return await super()._post(endpoint, data, **kwargs)


class Down(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        raise httpx.ConnectError("connection refused")


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


def make(tmp_path, env, down: bool = False):
    h = Harness(tmp_path)
    h.bot = FilesBot()
    h.gw.bot = h.bot
    transport = (
        Down() if down else httpx.ASGITransport(app=create_app(env.svc, TokenRegistry(env.db, TOKENS.get)))
    )
    settings = FilesSettings(home=env.home, caller="pilot", token=PILOT_TOKEN)
    desk = h.gw.files
    desk.configure(settings, FilesClient("http://files.test", PILOT_TOKEN, transport=transport))

    async def fake_download(tg_file, dest):
        dest.write_bytes(h.payloads[tg_file])

    desk.download = fake_download
    h.payloads = {}
    return h


def upload(h, uid: int, name: str, content: bytes, thread_id=None, caption=None, user=AUTH) -> Update:
    tg_file = f"F{uid}"
    h.payloads[tg_file] = content
    msg = {
        "message_id": uid + 10,
        "date": 1_790_000_000,
        "chat": {"id": user, "type": "private"},
        "from": {"id": user, "is_bot": False, "first_name": "S"},
        "document": {
            "file_id": tg_file,
            "file_unique_id": f"u{uid}",
            "file_name": name,
            "file_size": len(content),
        },
    }
    if caption:
        msg["caption"] = caption
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
        msg["is_topic_message"] = True
    return Update.de_json({"update_id": uid, "message": msg}, h.bot)


def text_msg(h, uid: int, text: str, reply_to: int | None = None, thread_id=None) -> Update:
    msg = {
        "message_id": uid + 10,
        "date": 0,
        "text": text,
        "chat": {"id": AUTH, "type": "private"},
        "from": {"id": AUTH, "is_bot": False, "first_name": "S"},
    }
    if reply_to is not None:
        msg["reply_to_message"] = {"message_id": reply_to, "date": 0, "chat": {"id": AUTH, "type": "private"}}
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
        msg["is_topic_message"] = True
    return Update.de_json({"update_id": uid, "message": msg}, h.bot)


def press(h, uid: int, data: str, message_id: int, user: int = AUTH) -> Update:
    return Update.de_json(
        {
            "update_id": uid,
            "callback_query": {
                "id": f"cb{uid}",
                "chat_instance": "ci",
                "data": data,
                "from": {"id": user, "is_bot": False, "first_name": "S"},
                "message": {
                    "message_id": message_id,
                    "date": 0,
                    "chat": {"id": user, "type": "private"},
                    "text": "x",
                },
            },
        },
        h.bot,
    )


def edits(h) -> list[dict]:
    return [d for e, d in h.bot.calls if e == "editMessageText"]


def buttons(markup) -> list[str]:
    if markup is None:
        return []
    if isinstance(markup, str):
        markup = json.loads(markup)
    if not isinstance(markup, dict):
        markup = markup.to_dict()
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


async def receive(h, env, uid=1, name="Statement_Oct_2026.pdf", content=PDF, **kw) -> tuple[int, int]:
    """Upload -> card sent -> service lands it -> card edited. Returns (card message id, file id)."""
    assert await h.gw.handle_update(upload(h, uid, name, content, **kw)) == "processed"
    card_id = h.bot._msg_id  # FakeBot numbers sent messages; the card is the last one
    env.svc.tick(now=0.0)
    await h.gw.files.tick()
    fid = env.db.one("SELECT file_id FROM file ORDER BY file_id DESC LIMIT 1")["file_id"]
    return card_id, fid


async def propose(h, env, fid, **verdict):
    v = {"category": "finance", "subject": "chase-bank", "title": "Chase statement", "tags": ["bank"],
         "confidence": 0.92, "doc_date": "2026-10-01"}  # fmt: skip
    v.update(verdict)
    fexit.propose(env.p, fid, v, by="model")
    await h.gw.files.tick()


# ---- the card lifecycle --------------------------------------------------------------------------


async def test_one_card_per_file_edited_in_place_and_yes_files_it(tmp_path, env):
    h = make(tmp_path, env)
    assert await h.gw.handle_update(upload(h, 1, "Statement_Oct_2026.pdf", PDF)) == "processed"
    sent = h.bot.sent()
    assert (
        len(sent) == 1
        and "Saved Statement_Oct_2026.pdf" in sent[0]["text"]
        and "Reading it" in sent[0]["text"]
    )
    card_id = h.bot._msg_id
    # the hand-off is in the service's spool, payload under <home>/tmp
    ho = json.loads((env.cfg.spool_in / "pilot" / "tg-1.json").read_text())
    assert ho["caller"] == "pilot" and ho["scope"] == "personal" and ho["source"]["chat_id"] == str(AUTH)
    assert ho["file"].startswith(str(env.cfg.tmp_dir))

    env.svc.tick(now=0.0)
    await h.gw.files.tick()
    fid = env.db.one("SELECT file_id FROM file")["file_id"]
    assert edits(h)[-1]["message_id"] == card_id
    assert buttons(edits(h)[-1].get("reply_markup")) == [f"fp:c:{fid}"]

    await propose(h, env, fid)
    last = edits(h)[-1]
    assert last["message_id"] == card_id and "File in finance/chase-bank/2026?" in last["text"]
    assert "Confidence 0.92" in last["text"]
    assert buttons(last["reply_markup"]) == [f"fp:y:{fid}", f"fp:c:{fid}", f"fp:n:{fid}"]

    assert await h.gw.handle_update(press(h, 2, f"fp:y:{fid}", card_id)) == "processed"
    assert env.db.one("SELECT status FROM file")["status"] == "filed"
    last = edits(h)[-1]
    assert (
        last["message_id"] == card_id and "Filed Chase statement in finance/chase-bank/2026" in last["text"]
    )
    assert not buttons(last.get("reply_markup"))
    # the filed event arrives afterwards: same card, never a second message
    await h.gw.files.tick()
    assert all(e["message_id"] == card_id for e in edits(h))
    assert len(h.bot.sent()) == 1
    assert not list((env.cfg.spool_out / "pilot").glob("*.json"))  # every event rendered -> done/


async def test_events_out_of_order_never_move_a_card_back(tmp_path, env):
    h = make(tmp_path, env)
    _, fid = await receive(h, env)
    await propose(h, env, fid)
    n = len(edits(h))
    # a late 'landed' (e.g. re-emitted after a restart) must not replace the proposal
    from agent_harbor.files import spool

    spool.emit(env.cfg.spool_out, "pilot", "landed", fid, {"handoff": "tg-1", "size": 1})
    await h.gw.files.tick()
    assert len(edits(h)) == n


async def test_not_now_leaves_it_in_the_inbox(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env)
    await propose(h, env, fid)
    await h.gw.handle_update(press(h, 5, f"fp:n:{fid}", card_id))
    assert env.db.one("SELECT status FROM file")["status"] == "awaiting_confirm"
    assert "left in your inbox" in edits(h)[-1]["text"]


async def test_change_subfolder_reply_and_always_creates_a_rule_that_files_the_next_one(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env)
    await propose(h, env, fid, category="home", subject=None)
    await h.gw.handle_update(press(h, 10, f"fp:c:{fid}", card_id))
    picker = buttons(edits(h)[-1]["reply_markup"])
    cats = [b.split(":")[3] for b in picker if b.startswith("fp:k:")]
    assert len(cats) == 3 and "home" not in cats and f"fp:o:{fid}" in picker
    await h.gw.handle_update(press(h, 11, f"fp:o:{fid}", card_id))
    assert len([b for b in buttons(edits(h)[-1]["reply_markup"]) if b.startswith("fp:k:")]) == 12

    await h.gw.handle_update(press(h, 12, f"fp:k:{fid}:finance", card_id))
    assert "Reply to this message with a subfolder" in edits(h)[-1]["text"]
    # the subfolder as a real reply to the card
    assert await h.gw.handle_update(text_msg(h, 13, "Chase Bank", reply_to=card_id)) == "processed"
    f = env.db.one("SELECT f.status, f.subfolder, f.final_path FROM file f")
    assert f["status"] == "filed" and f["subfolder"] == "chase-bank"
    assert "/finance/chase-bank/" in f["final_path"]
    last = edits(h)[-1]
    assert "Always do this for files named like statement_oct_*.pdf?" in last["text"]
    assert buttons(last["reply_markup"]) == [f"fp:a:{fid}", f"fp:j:{fid}"]
    assert not any(t["text"].endswith("Chase Bank") for t in h.bot.sent())  # not sent to an agent

    await h.gw.handle_update(press(h, 14, f"fp:a:{fid}", card_id))
    # W22: the tap creates the rule at once in the one `rule` table (no spool file)
    assert not list((env.home / "spool" / "rules-pending").glob("files-*.json"))
    rule = h.db.one("SELECT * FROM rule")
    assert rule["domain"] == "files" and rule["status"] == "active" and rule["origin"] == "button"
    assert json.loads(rule["condition"]) == {"caller": "pilot", "name_like": "statement_oct_*", "ext": "pdf"}
    assert json.loads(rule["effect"]) == {"category": "finance", "subject": "chase-bank"}
    assert h.db.one("SELECT * FROM audit_event WHERE operation='rule.request'")["result"] == "pending"
    added = h.db.one("SELECT * FROM audit_event WHERE operation='rule.add'")
    assert added["entity"] == f"rule:{rule['rule_id']}"
    last = edits(h)[-1]
    assert f"Saved as rule {rule['rule_id']}" in last["text"] and not buttons(last.get("reply_markup"))
    # the late filed event keeps the answer (no question again)
    await h.gw.files.tick()
    assert "Always do this" not in edits(h)[-1]["text"]

    # W22 end to end: harbor-files reads the rule READ-ONLY from agent.sqlite; the next file with the
    # same name pattern is proposed by the rule (no model), and the coordinator counts the hit
    from agent_harbor.files.rules import AgentDbRules

    env.p.rules = AgentDbRules(h.db.path, cache_s=0)
    _, fid2 = await receive(h, env, uid=30, name="Statement_Oct_2025.pdf", content=PDF + b"2025")
    assert env.db.one("SELECT status, classified_by FROM file WHERE file_id=?", (fid2,))["classified_by"] == (
        f"rule:{rule['rule_id']}"
    )
    assert f"(your rule {rule['rule_id']})" in edits(h)[-1]["text"]
    assert h.db.one("SELECT hits FROM rule")["hits"] == 1


async def test_just_this_one_and_one_word_subfolder_without_reply(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env)
    await h.gw.handle_update(press(h, 20, f"fp:c:{fid}", card_id))
    await h.gw.handle_update(press(h, 21, f"fp:k:{fid}:home", card_id))
    await h.gw.handle_update(text_msg(h, 22, "telmex"))  # one word, the only card waiting
    assert env.db.one("SELECT subfolder FROM file")["subfolder"] == "telmex"
    await h.gw.handle_update(press(h, 23, f"fp:j:{fid}", card_id))
    assert not list((env.home / "spool" / "rules-pending").glob("*.json"))
    # a normal sentence afterwards goes to the agent as usual (no card waits)
    await h.gw.handle_update(text_msg(h, 24, "what is the weather"))
    assert h.db.one("SELECT COUNT(*) AS n FROM task")["n"] == 1


async def test_new_top_level_category_approve(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env, name="vacunas-perro.pdf")
    await propose(h, env, fid, category="pets", subject=None, title="Vacunas Firulais")
    last = edits(h)[-1]
    assert "Create top-level category 'pets'?" in last["text"]
    assert buttons(last["reply_markup"]) == [f"fp:ap:{fid}", f"fp:ua:{fid}"]
    await h.gw.handle_update(press(h, 30, f"fp:ap:{fid}", card_id))
    cat = env.db.one("SELECT * FROM category WHERE path='pets'")
    assert cat["level"] == 1 and cat["approved_by"] == "human:pilot"
    assert env.db.one("SELECT status FROM file")["status"] == "filed"
    assert "/pets/" in env.db.one("SELECT final_path FROM file")["final_path"]


async def test_duplicate_card_offers_open(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env)
    await propose(h, env, fid)
    await h.gw.handle_update(press(h, 40, f"fp:y:{fid}", card_id))
    await h.gw.handle_update(upload(h, 41, "again.pdf", PDF))
    env.svc.tick(now=0.0)
    await h.gw.files.tick()
    await h.gw.flush_outbox()
    last = edits(h)[-1]
    assert "Already filed on" in last["text"] and "finance/chase-bank/2026" in last["text"]
    assert buttons(last["reply_markup"]) == [f"fp:x:{fid}"]


# ---- degrade: harbor-files down or not installed --------------------------------------------------


async def test_service_down_file_saved_processing_later(tmp_path, env):
    h = make(tmp_path, env, down=True)
    assert await h.gw.handle_update(upload(h, 1, "scan.pdf", PDF)) == "processed"
    txt = h.bot.sent()[-1]["text"]
    assert "Saved scan.pdf" in txt and "processed later" in txt
    assert (env.cfg.spool_in / "pilot" / "tg-1.json").exists()  # the spool works without the service
    assert await h.gw.handle_update(text_msg(h, 2, "/find chase")) == "processed"
    assert "not responding" in h.bot.sent()[-1]["text"]
    # when the service comes up later, it processes the waiting hand-off and the card follows
    h.gw.files.client = FilesClient(
        "http://files.test",
        PILOT_TOKEN,
        transport=httpx.ASGITransport(app=create_app(env.svc, TokenRegistry(env.db, TOKENS.get))),
    )
    env.svc.tick(now=0.0)
    await h.gw.files.tick()
    assert "Reading it" in edits(h)[-1]["text"]


async def test_no_token_means_api_off_but_uploads_still_spool(tmp_path, env):
    h = make(tmp_path, env)
    h.gw.files.configure(
        FilesSettings(home=env.home, caller="pilot", token=None),
        FilesClient("http://files.test", None, transport=Down()),
    )
    h.gw.files.download = lambda tg, dest: _write(dest, PDF)
    await h.gw.handle_update(upload(h, 1, "a.pdf", PDF))
    assert (env.cfg.spool_in / "pilot" / "tg-1.json").exists()
    await h.gw.handle_update(text_msg(h, 2, "/inbox"))
    assert "not set up" in h.bot.sent()[-1]["text"]


async def _write(dest, data):
    dest.write_bytes(data)


async def test_upload_replay_is_idempotent(tmp_path, env):
    h = make(tmp_path, env)
    u = upload(h, 1, "a.pdf", PDF)
    await h.gw.files.on_upload(u)
    await h.gw.files.on_upload(u)  # recovery replays the same update
    assert len(h.db.query("SELECT * FROM outbound_message")) == 1
    store = CardStore(h.gw.files.settings.card_store)
    store.load()
    assert list(store.cards) == ["tg-1"]
    assert len(list((env.cfg.spool_in / "pilot").glob("*.json"))) == 1


async def test_too_large_upload_is_refused_before_download(tmp_path, env):
    h = make(tmp_path, env)
    u = upload(h, 1, "big.mov", b"x")
    u.message.document._unfreeze()
    u.message.document.file_size = 25 * 1024 * 1024

    async def boom(tg, dest):
        raise AssertionError("must not download")

    h.gw.files.download = boom
    await h.gw.handle_update(u)
    assert "up to 20 MB" in h.bot.sent()[-1]["text"]
    assert not (env.cfg.spool_in / "pilot").exists() or not list((env.cfg.spool_in / "pilot").glob("*.json"))


# ---- authorization --------------------------------------------------------------------------------


async def test_buttons_and_uploads_only_for_the_authorized_user(tmp_path, env):
    h = make(tmp_path, env)
    card_id, fid = await receive(h, env)
    await propose(h, env, fid)
    # a stranger's button never reaches the desk (gateway lock), and his upload is not downloaded
    assert await h.gw.handle_update(press(h, 50, f"fp:y:{fid}", card_id, user=STRANGER)) == "rejected"
    assert await h.gw.handle_update(upload(h, 51, "x.pdf", PDF, user=STRANGER)) == "rejected"
    assert env.db.one("SELECT status FROM file WHERE file_id=?", (fid,))["status"] == "awaiting_confirm"
    assert not (env.cfg.spool_in / "pilot" / "tg-51.json").exists()
    # defense in depth: the desk itself refuses another user even if called directly
    await h.gw.files.on_callback(press(h, 52, f"fp:y:{fid}", card_id, user=STRANGER))
    assert env.db.one("SELECT status FROM file WHERE file_id=?", (fid,))["status"] == "awaiting_confirm"
    assert h.db.one("SELECT result FROM audit_event WHERE operation='files.callback'")["result"] == "refused"
    # malformed button data is refused
    await h.gw.handle_update(press(h, 53, "fp:zz:1", card_id))
    await h.gw.handle_update(press(h, 54, "fp:y:abc", card_id))
    assert env.db.one("SELECT status FROM file WHERE file_id=?", (fid,))["status"] == "awaiting_confirm"


# ---- project topic default -------------------------------------------------------------------------


async def test_project_topic_defaults_to_projects_slug(tmp_path, env):
    h = make(tmp_path, env)
    h.db.save_topic(AUTH, "projdir:mini-worker:My App", 777, "My App", "mini-worker")
    card_id, fid = await receive(h, env, name="diagram.pdf", thread_id=777)
    last = edits(h)[-1]
    assert f"fp:p:{fid}" in buttons(last["reply_markup"])
    await h.gw.handle_update(press(h, 60, f"fp:p:{fid}", card_id))
    f = env.db.one(
        "SELECT f.scope, f.subfolder, c.path AS cat FROM file f JOIN category c USING (category_id)"
    )
    assert (f["scope"], f["cat"], f["subfolder"]) == ("personal", "projects", "my-app")
    assert "Always do this for files sent in the my-app topic?" in edits(h)[-1]["text"]


# ---- commands and list buttons --------------------------------------------------------------------


async def _file(h, env, uid, name, content, category, subject, title, date):
    card_id, fid = await receive(h, env, uid=uid, name=name, content=content)
    await propose(h, env, fid, category=category, subject=subject, title=title, doc_date=date)
    await h.gw.handle_update(press(h, uid + 1000, f"fp:y:{fid}", card_id))
    return fid


async def test_find_filters_files_inbox_send_details(tmp_path, env):
    h = make(tmp_path, env)
    f1 = await _file(
        h, env, 1, "telmex.pdf", PDF + b"telmex", "home", "telmex", "Recibo Telmex", "2025-03-01"
    )
    f2 = await _file(
        h, env, 2, "chase.pdf", PDF + b"chase2", "finance", "chase-bank", "Chase statement", "2026-10-01"
    )
    await receive(h, env, uid=3, name="waiting.pdf", content=PDF + b"pending")

    await h.gw.handle_update(text_msg(h, 100, "/find recibo"))
    out = h.bot.sent()[-1]
    assert "Recibo Telmex" in out["text"] and buttons(out["reply_markup"]) == [f"fp:x:{f1}", f"fp:d:{f1}"]
    await h.gw.handle_update(text_msg(h, 101, "/find in:finance 2026"))
    assert "Chase statement" in h.bot.sent()[-1]["text"] and "Telmex" not in h.bot.sent()[-1]["text"]
    await h.gw.handle_update(text_msg(h, 102, "/find type:pdf 2025"))
    assert "Recibo Telmex" in h.bot.sent()[-1]["text"] and "Chase" not in h.bot.sent()[-1]["text"]
    await h.gw.handle_update(text_msg(h, 103, "/find"))
    assert "Usage: /find" in h.bot.sent()[-1]["text"]

    await h.gw.handle_update(text_msg(h, 104, "/files"))
    t = h.bot.sent()[-1]["text"]
    assert "Chase statement" in t and "Recibo Telmex" in t and "Waiting for you: 1" in t
    await h.gw.handle_update(text_msg(h, 105, "/inbox"))
    out = h.bot.sent()[-1]
    assert "waiting.pdf" in out["text"]
    fid3 = env.db.one("SELECT file_id FROM file WHERE original_name='waiting.pdf'")["file_id"]
    assert buttons(out["reply_markup"]) == [f"fp:i:{fid3}"]
    n = len(h.bot.sent())
    await h.gw.handle_update(press(h, 106, f"fp:i:{fid3}", 1))
    assert len(h.bot.sent()) == n + 1 and f"fp:c:{fid3}" in buttons(h.bot.sent()[-1]["reply_markup"])

    await h.gw.handle_update(press(h, 107, f"fp:d:{f2}", 1))
    assert "Category: finance" in h.bot.sent()[-1]["text"]
    await h.gw.handle_update(press(h, 108, f"fp:x:{f2}", 1))
    docs = [d for e, d in h.bot.calls if e == "sendDocument"]
    assert len(docs) == 1
    assert not list((env.cfg.spool_out / "pilot" / "export").iterdir())  # sent, then deleted


# ---- pure helpers ----------------------------------------------------------------------------------


def test_parse_find_and_patterns():
    assert parse_find("chase in:finance type:PDF 2025") == (
        "chase",
        {"category": "finance", "kind": "pdf", "year": "2025"},
    )
    assert parse_find("in:../etc type:a;b") == ("in:../etc type:a;b", {})
    assert name_pattern("Statement_Oct_2026.pdf") == ("statement_oct_*", "pdf")
    assert name_pattern("20261001.jpg") == ("", "jpg")
    assert project_slug("project:Agent Harbor") == "agent-harbor"
    assert project_slug("projdir:mini-worker:Foo_Bar") == "foo-bar"
    assert project_slug("mac_mini") is None


def test_render_never_puts_markdown_in_names_and_rule_question_plain():
    text, _ = render({"name": "*evil*`[x](y)`.pdf", "size": 10, "kind": "received"})
    assert "*evil*" not in text and "`" not in text
    rq = rule_question(
        {"name": "IMG_2026.jpg"}, {"original_name": "IMG_2026.jpg", "ext": "jpg"}, "media", None, "pilot"
    )
    assert rq["plain"] == "files named like img_*.jpg go to media"
    assert rq["condition"] == {"caller": "pilot", "name_like": "img_*", "ext": "jpg"}


# ---- wave A integration (task 0050): W9's trust contract on W10's hand-offs ---------------------------


async def test_bot_upload_is_trusted_by_the_lanes_and_only_that_one(tmp_path, env):
    """W9 enriches without the Q11 switch only when source.channel == "telegram" and
    source.sender_id == 1000000001 (files/lanes/policy.py). W10's hand-off must carry both."""
    from agent_harbor.files.lanes import policy

    h = make(tmp_path, env)
    assert await h.gw.handle_update(upload(h, 1, "Statement_Oct_2026.pdf", PDF)) == "processed"
    ho = json.loads((env.cfg.spool_in / "pilot" / "tg-1.json").read_text())
    assert ho["source"]["channel"] == "telegram" and ho["source"]["sender_id"] == "1000000001"
    env.svc.tick(now=0.0)
    src = env.db.one("SELECT channel, sender_id FROM file_source ORDER BY source_id LIMIT 1")
    assert policy.is_trusted(src["channel"], src["sender_id"]) is True
    # the same file from any other sender or channel, or without one of the fields, is untrusted
    assert policy.is_trusted("telegram", str(STRANGER)) is False
    assert policy.is_trusted("mail", "1000000001") is False
    assert policy.is_trusted("telegram", None) is False and policy.is_trusted(None, "1000000001") is False
