"""`/failures`, `/failure <n>` and the failure buttons (task 0100 F1; handoff 2026-10-29 item 1.4, 1.6).

Plain code, no model (CLAUDE.md Rule 1). The same scope-bound readers as the engine ops
`failure_list` / `failure_get` (agent_harbor.failures). The Telegram detail view is the short one
(failures.detail_text full=False): his request text, what was tried (tool names), the cause and
the status; never the raw error text or the session's last message.

- `/failures`: the last 10 failed runs in plain words.
- `/failure <n>`: one record with [Retry] [Drop].
- Buttons `fl:<s|r|d>:<id>:<hash>`: [Show details] (on the final failure line), [Retry], [Drop].
  The hash binds the tap to that record; only the record's own person may tap.
"""

from __future__ import annotations

import logging

from agent_harbor import failures as F
from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says

log = logging.getLogger("agent_harbor.gateway.failures")

COMMANDS = ("failures", "failure")
USAGE = "Usage: /failures, /failure <n>."


class FailuresDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    def _say(self, chat_id, thread_id, cid, text: str, markup=None) -> None:
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )

    def _who(self, uid) -> tuple[str, str] | None:
        """(person, scope) of the sender: his own records only (the gateway is user-ID locked)."""
        person = PF.ProfileStore(self.db).person_for_user(uid) if uid is not None else None
        return (person, f"personal:{person}") if person else None

    async def on_command(self, update, cmd: str, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/{cmd} {rest}".strip()[:500])
        if done:
            return
        who = self._who(uid)
        if who is None:
            self._say(chat_id, thread_id, cid, "No failures for you here.")
        else:
            text, markup = self.handle(who[0], who[1], cmd, rest.strip())
            self._say(chat_id, thread_id, cid, text, markup)
        await self.gw.flush_outbox()

    def handle(self, person: str, scope: str, cmd: str, rest: str) -> tuple[str, dict | None]:
        words = rest.split()
        if cmd == "failures" or not words:
            if words:
                return USAGE, None
            return F.list_text(self.db, person, scope), None
        if len(words) != 1 or not words[0].isdigit():
            return USAGE, None
        rec = F.get(self.db, int(words[0]))
        if rec is None or rec["person"] != person or rec["scope"] != scope:
            return f"No failure {words[0]} for you.", None
        return F.detail_text(rec), F.actions_markup(rec)

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return str(data or "").startswith(F.CB_PREFIX)

    def on_tap(self, uid, data: str) -> tuple[str, tuple[str, dict | None] | None]:
        """(short answer, (message text, markup) to post or None). Checks: a known person, the
        record is theirs, the hash matches the record."""
        parsed = F.parse_callback(data)
        who = self._who(uid)
        if parsed is None or who is None:
            return "Not for you.", None
        action, fid, h = parsed
        rec = F.get(self.db, fid)
        if rec is None or rec["person"] != who[0] or rec["scope"] != who[1] or F.record_hash(rec) != h:
            return "That button is no longer valid.", None
        if action == "s":
            return "Details below.", (F.detail_text(rec), F.actions_markup(rec))
        if rec["status"] in ("resolved", "dropped"):
            return f"Failure {fid} is already {F.STATUS_WORDS[rec['status']]}.", None
        if action == "d":
            F.update(self.db, fid, status="dropped", next_action="none", resolved_at=self.db.now())
            self.db.audit(f"telegram:{uid}", "failure.drop", "ok", entity=f"failure:{fid}")
            return "Dropped.", (f"Failure {fid} dropped. Nothing more will be tried.", None)
        return self._retry(uid, rec)

    def _retry(self, uid, rec) -> tuple[str, tuple[str, dict | None] | None]:
        fid = int(rec["failure_id"])
        if rec["task_id"] is None:
            return "Job runs retry on their schedule.", (
                f"Failure {fid} is a job run: it runs again at its next time (/job {rec['job_id']}).",
                None,
            )
        # F2's rerun (a new task linked to the original) when it is there; else the plain /retry
        try:
            from agent_harbor import replan

            res = replan.rerun(self.db, rec["person"], rec["scope"], fid, note="")
        except Exception:  # noqa: BLE001 - F2 not filled or broken: fall back to /retry
            log.exception("replan.rerun for failure %s", fid)
            res = None
        if res is not None and res.available:
            if not res.ok:
                return "Not retried.", (f"Not retried: {res.text}", None)
            self.db.audit(f"telegram:{uid}", "failure.retry", "ok", entity=f"failure:{fid}")
            return "Queued again.", (f"Failure {fid}: {res.text}", None)
        ok, why = self.db.retry_task(int(rec["task_id"]), actor=f"telegram:{int(uid)}")
        if not ok:
            return "Not retried.", (f"Not retried: {why}.", None)
        F.update(self.db, fid, status="rerun", next_action="retry", rerun_task_id=int(rec["task_id"]))
        return "Queued again.", (
            "Queued again (task %04d). A late result from the earlier attempt is ignored."
            % int(rec["task_id"]),
            None,
        )

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        text, post = self.on_tap(uid, q.data)
        await self.gw.bot.answer_callback_query(q.id, text=text[:190])
        if post is not None and chat is not None:
            thread_id = getattr(msg, "message_thread_id", None)
            topic = self.gw.service.topic_for(chat.id, thread_id)
            cid = self.db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
            self._say(chat.id, thread_id, cid, post[0], post[1])
        await self.gw.flush_outbox()
