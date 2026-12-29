"""Shared helpers for the Phase 1 tests: fake Telegram transport, update builders, a wired-up
coordinator over a temp SQLite, and worker clients over FastAPI's TestClient."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from telegram import Bot, Update

from agent_harbor.config import CoordinatorConfig
from agent_harbor.coordinator.api import create_app
from agent_harbor.coordinator.service import Coordinator
from agent_harbor.db.repository import Database
from agent_harbor.gateway.telegram_gateway import TelegramGateway
from agent_harbor.worker.settings import WorkerConfig

AUTH = 1000000001
STRANGER = 111222333
MINI_TOKEN = "a1" * 32  # test-only values, not real tokens
MACBOOK_TOKEN = "b2" * 32
FIXTURES = Path(__file__).parent / "fixtures"
FAKE_CLAUDE = FIXTURES / "fake_claude"
FAKE_CAFFEINATE = FIXTURES / "fake_caffeinate"


class FakeBot(Bot):
    """PTB Bot whose HTTP layer is replaced: records every Bot API call, returns canned results."""

    def __init__(self) -> None:
        super().__init__(token="1:fake")
        with self._unfrozen():
            self.calls: list[tuple[str, dict]] = []
            self._msg_id = 1000
            self._thread_id = 500

    async def _post(self, endpoint, data=None, **kwargs):
        data = dict(data or {})
        self.calls.append((endpoint, data))
        if endpoint == "sendMessage":
            self._msg_id += 1
            return {
                "message_id": self._msg_id,
                "date": 0,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
                "message_thread_id": data.get("message_thread_id"),
            }
        if endpoint == "sendDocument":  # task 0064: project channel documents
            self._msg_id += 1
            return {
                "message_id": self._msg_id,
                "date": 0,
                "chat": {"id": data["chat_id"], "type": "private"},
                "caption": data.get("caption"),
                "message_thread_id": data.get("message_thread_id"),
            }
        if endpoint == "createForumTopic":
            self._thread_id += 1
            return {"message_thread_id": self._thread_id, "name": data["name"], "icon_color": 7322096}
        if endpoint == "editMessageText":
            return {
                "message_id": data["message_id"],
                "date": 0,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
            }
        if endpoint in ("answerCallbackQuery", "sendChatAction", "setMyCommands", "reopenForumTopic"):
            return True
        if endpoint == "getUpdates":
            return []
        raise AssertionError(f"unexpected Bot API call {endpoint}")

    def sent(self) -> list[dict]:
        """sendMessage calls as the owner sees them: for parse_mode=HTML, "text" is the text after
        Telegram's entity parsing (tags removed, entities decoded) and "html" the raw HTML."""
        return [_seen(d) for e, d in self.calls if e == "sendMessage"]


def _seen(d: dict) -> dict:
    if d.get("parse_mode") != "HTML":
        return d
    return {**d, "html": d["text"], "text": html.unescape(re.sub(r"<[^<>]*>", "", d["text"]))}


def msg_update(
    bot: Bot,
    update_id: int,
    text: str,
    user_id: int = AUTH,
    chat_type: str = "private",
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> Update:
    chat_id = user_id if chat_id is None else chat_id
    msg = {
        "message_id": update_id + 10,
        "date": 0,
        "text": text,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": user_id, "is_bot": False, "first_name": "U"},
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
        msg["is_topic_message"] = True
    return Update.de_json({"update_id": update_id, "message": msg}, bot)


def cb_update(bot: Bot, update_id: int, user_id: int = AUTH, chat_type: str = "private") -> Update:
    return Update.de_json(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "chat_instance": "ci",
                "data": "approve:1",
                "from": {"id": user_id, "is_bot": False, "first_name": "U"},
                "message": {
                    "message_id": 5,
                    "date": 0,
                    "chat": {"id": user_id, "type": chat_type},
                    "text": "x",
                },
            },
        },
        bot,
    )


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class Harness:
    def __init__(self, tmp: Path, clock: Clock | None = None, home: Path | None = None):
        self.tmp = tmp
        self.clock = clock or Clock()
        # home: Phase 3 tests share harbor-merge's data dir (one agent.sqlite, as on the mini)
        self.cfg = CoordinatorConfig(home=home or tmp / "agent-system")
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.cfg.db_path, self.clock)
        self.db.migrate()
        self.service = Coordinator(self.db, self.cfg)
        self.bot = FakeBot()
        self.gw = TelegramGateway(self.bot, self.service, AUTH)
        self.app = create_app(self.service, {MINI_TOKEN: "mini-worker", MACBOOK_TOKEN: "macbook-worker"})
        self._uid = 0

    def reopen(self) -> Harness:
        """Simulate a coordinator restart: new process objects over the same database file."""
        self.db.close()
        h = Harness.__new__(Harness)
        h.tmp, h.clock, h.cfg = self.tmp, self.clock, self.cfg
        h.db = Database(self.cfg.db_path, self.clock)
        h.db.migrate()
        h.service = Coordinator(h.db, h.cfg)
        h.bot = FakeBot()
        h.gw = TelegramGateway(h.bot, h.service, AUTH)
        h.app = create_app(h.service, {MINI_TOKEN: "mini-worker", MACBOOK_TOKEN: "macbook-worker"})
        h._uid = self._uid
        return h

    def next_uid(self) -> int:
        self._uid += 1
        return self._uid

    async def send(self, text: str, thread_id: int | None = None, **kw) -> str:
        return await self.gw.handle_update(
            msg_update(self.bot, self.next_uid(), text, thread_id=thread_id, **kw)
        )

    async def start(self) -> dict[str, int]:
        await self.send("/start")
        return {r["topic_key"]: r["message_thread_id"] for r in self.db.topics(AUTH)}

    def client(self, token: str | None) -> TestClient:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        # a loopback peer: the API's source allowlist (WP4) refuses TestClient's default "testclient"
        return TestClient(self.app, headers=headers, client=("127.0.0.1", 50000))

    def register(self, token: str) -> TestClient:
        c = self.client(token)
        r = c.post("/v1/register", json={"protocol_version": 1, "hostname": "h", "claude_version": "2.1.310"})
        assert r.status_code == 200, r.text
        return c

    def worker_cfg(self, **kw) -> WorkerConfig:
        base = dict(
            workspaces_root=self.tmp / "workspaces",
            claude_bin=str(FAKE_CLAUDE),
            caffeinate=str(FAKE_CAFFEINATE),
            progress_interval_s=0.2,
            run_timeout_s=30,
            # never the real ~/agent-system or ~/agent-workspaces (tests stay offline and local)
            journal_path=self.tmp / "worker-state" / "journal.sqlite",
            dev_root=self.tmp / "dev-workspaces",
            git_config_path=self.tmp / "worker-state" / "worker.gitconfig",
            ssh_key=self.tmp / "worker-state" / "agent-harbor-worker",
            audit_log_path=self.tmp / "worker-state" / "logs" / "claude-audit.jsonl",
            session_root=self.tmp / "worker-state" / "sessions",
            personal_tools_root=self.tmp / "worker-state" / "agent-tools",  # task 0074
        )
        base.update(kw)
        return WorkerConfig(**base)
