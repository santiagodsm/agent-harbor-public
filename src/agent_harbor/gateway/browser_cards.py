"""The quiet [Watch] card (the design notes; task 0111 B3).

When a browser host starts for a task that came from his private chat, the coordinator
(coordinator/browser_api.py, `POST /v1/browser/grant`) posts one message without a notification in
the task's topic: "<agent> is browsing example.com" with a [Watch] `web_app` button whose URL holds
the one-time grant token. The card is sent directly (not through the outbox) so the raw token is
never written to the database. When the browser closes (browser_session closed, or the task
finished) the message is edited to "closed"; a watch link that expired while the browser still runs
is edited to say so. Names come from agents.display; nothing here is specific to one agent.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import BadRequest, TelegramError

from agent_harbor import agents
from agent_harbor.db.repository import FINAL_TASK_STATES

log = logging.getLogger("agent_harbor.browser_cards")

LOOP_S = 15.0
SEND_TIMEOUT_S = 20.0


def card_text(agent_id: str | None, site: str) -> str:
    return f"{agents.display(agent_id)} is browsing {site}. Tap Watch to see the screen (view only)."


def closed_text(agent_id: str | None, site: str, why: str) -> str:
    if why == "expired":
        return f"{agents.display(agent_id)} is browsing {site}. The watch link expired."
    return f"{agents.display(agent_id)} browsed {site}: closed."


class BrowserCards:
    def __init__(self, gw, tailnet_host: str | None = None):
        from agent_harbor.coordinator.browser_api import TAILNET_HOST

        self.gw = gw
        self.db = gw.db
        self.tailnet_host = tailnet_host or os.environ.get("HARBOR_BROWSER_TAILNET_HOST") or TAILNET_HOST

    async def post_watch(self, chat_id: int, thread_id: int | None, agent_id: str, site: str, url: str):
        """Send the card; returns the Telegram message id. The URL is never logged."""
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Watch", web_app=WebAppInfo(url=url))]])
        msg = await asyncio.wait_for(
            self.gw.bot.send_message(
                chat_id=chat_id,
                text=card_text(agent_id, site),
                message_thread_id=thread_id,
                reply_markup=markup,
                disable_notification=True,
            ),
            SEND_TIMEOUT_S,
        )
        return msg.message_id

    def _due(self, now: datetime) -> list[tuple[object, str]]:
        rows = self.db.query(
            "SELECT g.*, c.chat_id, t.status AS task_status,"
            " (SELECT s.closed_at FROM browser_session s WHERE s.session_id = g.session_id) AS s_closed,"
            " (SELECT s.session_id FROM browser_session s WHERE s.session_id = g.session_id) AS s_id,"
            " (SELECT e.agent_id FROM execution e WHERE e.task_id = g.task_id"
            "  ORDER BY e.execution_id DESC LIMIT 1) AS agent_id"
            " FROM browser_grant g JOIN task t ON t.task_id = g.task_id"
            " JOIN conversation c ON c.conversation_id = t.conversation_id"
            " WHERE g.mode = 'watch' AND g.message_id IS NOT NULL AND g.outcome IS NULL"
        )
        out = []
        for r in rows:
            gone = r["task_status"] in FINAL_TASK_STATES or (
                r["session_id"] is not None and (r["s_id"] is None or r["s_closed"] is not None)
            )
            try:
                exp = datetime.fromisoformat(str(r["expires_at"]).replace("Z", "+00:00"))
            except ValueError:
                exp = now
            if gone:
                out.append((r, "closed"))
            elif exp.replace(tzinfo=exp.tzinfo or UTC) <= now:
                out.append((r, "expired"))
        return out

    async def close_finished(self) -> int:
        """Edit the cards of closed browsers (and expired links); close their grants. Returns how
        many were handled. A failed edit retries next round unless Telegram says the message is gone."""
        n = 0
        for r, why in self._due(self.db.clock()):
            try:
                await asyncio.wait_for(
                    self.gw.bot.edit_message_text(
                        chat_id=int(r["chat_id"]),
                        message_id=int(r["message_id"]),
                        text=closed_text(r["agent_id"], r["site"], why),
                        reply_markup=None,
                    ),
                    SEND_TIMEOUT_S,
                )
            except BadRequest as e:
                err = str(e).lower()
                if "not found" not in err and "not modified" not in err:
                    log.warning("watch card %s: edit refused: %s", r["grant_id"], e)
                    continue
            except (TelegramError, TimeoutError) as e:
                log.warning("watch card %s: edit failed: %s", r["grant_id"], type(e).__name__)
                continue
            with self.db.tx() as c:
                c.execute(
                    "UPDATE browser_grant SET closed_at=?, outcome=? WHERE grant_id=? AND outcome IS NULL",
                    (self.db.now(), why, r["grant_id"]),
                )
            self.db.audit("coordinator", "browser.watch_card", why, entity=f"grant:{r['grant_id']}")
            n += 1
        return n

    async def loop(self, stop: asyncio.Event, interval: float = LOOP_S) -> None:
        while not stop.is_set():
            try:
                await self.close_finished()
            except Exception:  # noqa: BLE001 - never kill the coordinator for a card edit
                log.exception("watch card round failed")
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                pass
