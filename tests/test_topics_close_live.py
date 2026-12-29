"""Task 0038 (night 1 W6, backlog item 11): can the bot close and reopen topics in the owner's
private chat? Live only (real Telegram); excluded by default.

Result 2026-10-27 (Bot API, private chat 1000000001): createForumTopic ok; closeForumTopic and
reopenForumTopic refused with 400 "Bad Request: the chat is not a supergroup forum";
deleteForumTopic ok. So /topics has no [Close] / [Reopen] buttons (Q10: item dropped). Re-run this
if Telegram changes private-chat topics; if it passes, the buttons can be built.

Run (MacBook, token from the Keychain, never printed):
  HARBOR_LIVE_TG_TOKEN="$(security find-generic-password -s agent-harbor-telegram-token -w)" \\
    uv run pytest -m live tests/test_topics_close_live.py
It creates one topic "W6 close test" and deletes it again. It never calls getUpdates (the
coordinator on the mini is polling with the same token).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

import pytest

pytestmark = pytest.mark.live

CHAT = 1000000001


def call(token: str, method: str, **params) -> dict:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}", data=urllib.parse.urlencode(params).encode()
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def test_bot_can_close_and_reopen_a_private_chat_topic():
    token = os.environ.get("HARBOR_LIVE_TG_TOKEN")
    if not token:
        pytest.skip("HARBOR_LIVE_TG_TOKEN not set")
    made = call(token, "createForumTopic", chat_id=CHAT, name="W6 close test")
    assert made.get("ok"), made.get("description")
    tid = made["result"]["message_thread_id"]
    try:
        closed = call(token, "closeForumTopic", chat_id=CHAT, message_thread_id=tid)
        reopened = call(token, "reopenForumTopic", chat_id=CHAT, message_thread_id=tid)
    finally:
        call(token, "deleteForumTopic", chat_id=CHAT, message_thread_id=tid)
    assert closed.get("ok") and reopened.get("ok"), (closed.get("description"), reopened.get("description"))
