"""`/rules`, the weekly review and the rules spool (W22, task 0056; PA 4.4, decisions 6 and 15).

- `/rules`: the standing rules of every domain (one `rule` table, NIGHT_PLAN Q5) with hit counts
  and a [Remove] button each. `/rules remove <n>` does the same by number. Removing goes through
  EngineDesk (`rule_remove`, origin `command`): the same operation, `engine_action` row and audit
  row as when Shelly removes a rule by words, and a confirmation with [Undo] (W14's button).
- `/rules rejected`: the rejected-proposal report (PA 5.3) for the last 7 days.
- `/rules review`: this week's review now (the Sunday one is sent by the loop below).
- The loop (coordinator task): every minute it loads `spool/rules-pending/` requests into rules
  (W10's [Always] fallback, idempotent by request id) and, on Sunday at 18:00 local, posts the
  weekly review in the Matters topic once (only when it has something to say).
- Buttons act only for the authorized user in his private chat (re-checked here, defense in
  depth: the gateway already admitted only him). Plain code, no model (CLAUDE.md Rule 1).
"""

from __future__ import annotations

import asyncio
import logging

from agent_harbor.agents import pilot_says
from agent_harbor.coordinator.rule_requests import spool_dir
from agent_harbor.engine import act
from agent_harbor.engine import jobs as J
from agent_harbor.engine import review as RV
from agent_harbor.engine import rules as R
from agent_harbor.gateway.matters_topic import TOPIC_KEY as MATTERS_KEY
from agent_harbor.gateway.matters_topic import TOPIC_NAME as MATTERS_NAME

log = logging.getLogger("agent_harbor.gateway.rules")

COMMANDS = ("rules",)
CB_PREFIX = "rl:"  # rl:r:<rule id> = [Remove]
MAX_BUTTONS = 15
SCAN_S = 60.0
DOMAIN_LABEL = {
    "engine": "Email and matters",
    "files": "Files",
    "alerts": "Alerts (designed, not active yet)",
}


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def review_markup(items: dict) -> dict | None:
    """Task 0087 (A6): the review's buttons, the /memory ones (mem:<a|r|f>:<id>:<hash>, handled and
    re-checked by gateway/memory_command.py: his user, his private chat, the hash of the item).
    Pending fact: [Accept] [Reject]; learned note: [Wrong] (= forget); a proposal about something
    he said: [Yes] (= confirm, still true) [No] (= forget)."""
    from agent_harbor.gateway import memory_command as MC

    if not items:
        return None
    person, scope = items["person"], items["scope"]
    rows = []

    def b(label: str, kind: str, d: dict) -> dict:
        i = int(d["memory_id"])
        return MC._btn(f"{label} {i}", f"{MC.CB}{kind}:{i}:{MC._h(person, scope, d)}")

    for d in items.get("pending") or []:
        rows.append([b("Accept", "a", d), b("Reject", "r", d)])
    for d in items.get("new") or []:
        rows.append([b("Wrong", "f", d)])
    for d in items.get("proposals") or []:
        rows.append([b("Yes", "a", d), b("No", "f", d)])
    return {"inline_keyboard": rows} if rows else None


def rules_text(rows) -> tuple[str, dict | None]:
    if not rows:
        return (
            'No rules yet. When you correct Shelly ("that\'s spam", "always file these in ...") or tap '
            "[Always] on a file card, the rule appears here.",
            None,
        )
    lines, kb = [f"Rules ({len(rows)}):"], []
    for domain in R.DOMAINS:
        part = [r for r in rows if r["domain"] == domain]
        if not part:
            continue
        lines.append(f"\n{DOMAIN_LABEL[domain]}:")
        for r in part:
            hits = f"{r['hits']} hit{'s' if r['hits'] != 1 else ''}"
            last = f", last {r['last_hit_at'][:10]}" if r["last_hit_at"] else ""
            lines.append(f"{r['rule_id']}. {r['plain']} ({hits}{last})")
            if len(kb) < MAX_BUTTONS:
                kb.append([_btn(f"Remove {r['rule_id']}", f"{CB_PREFIX}r:{r['rule_id']}")])
    if len(rows) > MAX_BUTTONS:
        lines.append(f"\nButtons for the first {MAX_BUTTONS}; /rules remove <n> for the rest.")
    return "\n".join(lines), {"inline_keyboard": kb}


class RulesDesk:
    def __init__(self, gateway):
        self.gw = gateway
        self.who = R.Who(act.DEFAULT_CALLER, act.DEFAULT_SCOPE, act.OWNER)

    @property
    def db(self):
        return self.gw.service.db

    @property
    def desk(self) -> act.EngineDesk:
        return self.gw.service.engine_desk

    @property
    def store(self) -> R.RuleStore:
        return R.RuleStore(self.db)

    @property
    def tz(self) -> str:
        return getattr(self.gw.service.cfg, "matters_tz", "") or J.local_tz_name()

    # ---- the command ------------------------------------------------------------------------------

    async def on_command(self, update, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/rules {rest}".strip())
        if done:
            return
        words = rest.strip().split()
        verb = words[0].lower() if words else ""
        markup = None
        if verb in ("remove", "delete", "rm") and len(words) == 2 and words[1].lstrip("#").isdigit():
            res = self.desk.call(
                self.desk.command_context(cid),
                "rule_remove",
                {"id": int(words[1].lstrip("#"))},
                request_id=f"tg:{update.update_id}",
            )
            text, markup = res.text, res.markup()
        elif verb == "rejected":
            text = RV.rejected_report(self.db, self.who.scope, self.db.clock())
        elif verb == "review":
            text, n = RV.build_review(self.db, self.who.scope, self.db.clock(), self.tz)
            if not n:
                text = "Nothing for the weekly review right now."
            else:  # task 0087 (A6): the learning part's buttons
                markup = review_markup(RV.review_items(self.db, self.who.scope, self.db.clock()))
        elif not verb:
            text, markup = rules_text(self.store.list(self.who.scope))
        else:
            text = "Usage: /rules, /rules remove <n>, /rules rejected, /rules review."
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )
        await self.gw.flush_outbox()

    # ---- buttons ----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return bool(data) and data.startswith(CB_PREFIX)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        if (
            uid != self.gw.authorized_user_id
            or msg is None
            or msg.chat.type != "private"
            or msg.chat.id != uid
        ):
            self.db.audit(f"telegram:{uid}", "rules.callback", "refused", metadata={"data": str(q.data)[:40]})
            await self.gw.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        parts = (q.data or "").split(":")
        if len(parts) != 3 or parts[1] != "r" or not (parts[2].isascii() and parts[2].isdigit()):
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        thread_id = getattr(msg, "message_thread_id", None)
        topic = self.gw.service.topic_for(msg.chat.id, thread_id)
        cid = self.db.conversation_for(msg.chat.id, thread_id, topic.key, topic.name, topic.target)[
            "conversation_id"
        ]
        res = self.desk.call(
            self.desk.command_context(cid),
            "rule_remove",
            {"id": int(parts[2])},
            request_id=f"tg:{update.update_id}",
        )
        await self.gw.bot.answer_callback_query(q.id, text=res.text[:190])
        if res.status == "ok":
            # the confirmation with [Undo] (W14's eng:u: button), then the list as it is now
            self.db.enqueue_outbound(
                msg.chat.id,
                thread_id,
                pilot_says(res.text),
                cid,
                None,
                "coordinator",
                reply_markup=res.markup(),
            )
            text, markup = rules_text(self.store.list(self.who.scope))
            try:
                await self.gw.edit_formatted(
                    msg.chat.id, msg.message_id, pilot_says(text), reply_markup=markup
                )
            except Exception:  # noqa: BLE001 - cosmetic: the old list stays, /rules shows the new one
                log.info("could not refresh the /rules message")
        await self.gw.flush_outbox()

    # ---- the loop: spool + weekly review ----------------------------------------------------------

    def drain(self) -> tuple[int, int]:
        home = self.gw.service.cfg.home
        loaded, bad = self.store.drain_spool(spool_dir(home))
        if loaded or bad:
            log.info("rules spool: %d request(s) loaded, %d refused (moved to bad/)", loaded, bad)
        return loaded, bad

    async def weekly(self) -> bool:
        """Post the Sunday review once. True if one was considered this round."""
        now = self.db.clock()
        week = RV.review_due(self.db, self.who.scope, now, self.tz)
        if week is None:
            return False
        if self._quiet(now):
            return False  # task 0087: nothing in his quiet hours (still within the late window)
        since = RV.last_review_at(self.db, self.who.scope)
        text, n = RV.build_review(self.db, self.who.scope, now, self.tz, since)
        markup = review_markup(RV.review_items(self.db, self.who.scope, now, since)) if n else None
        if n:
            matters = self.gw.matters
            topic = await matters.ensure_topic()
            if topic is None:
                return False  # Telegram unreachable: next round (still within the late window)
            thread = topic["message_thread_id"]
            conv = matters._conv(thread, MATTERS_KEY, MATTERS_NAME)
        with self.db.tx():
            if not RV.record_review(self.db, self.who, week, n):
                return False
            if n:
                self.db.enqueue_outbound(
                    self.gw.authorized_user_id,
                    thread,
                    pilot_says(text),
                    conv,
                    None,
                    "rules:review",
                    reply_markup=markup,
                )
                # task 0070: the pending profile changes, one card each, right after the review
                person = RV.profile_person(self.who.scope)
                desk = getattr(self.gw, "profile", None)
                if desk is not None and RV.pending_profile_changes(self.db, self.who.scope):
                    desk.post_cards(person, self.gw.authorized_user_id, thread, conv)
        log.info("weekly review %s: %d item(s)%s", week, n, "" if n else ", nothing sent")
        if n:
            await self.gw.flush_outbox()
        return True

    def _quiet(self, now) -> bool:
        from agent_harbor.awareness import settings as S

        try:
            person = S.person_for(self.db, self.who.scope)
            return bool(person) and S.in_quiet_hours(self.db, person, self.who.scope, now, self.tz)
        except Exception:  # noqa: BLE001 - no settings yet: the old behaviour
            return False

    async def loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.drain)
            except Exception:  # noqa: BLE001 - one bad round must not stop the loop
                log.exception("rules spool round failed")
            try:
                await self.weekly()
            except Exception:  # noqa: BLE001
                log.exception("weekly review round failed")
            try:
                await asyncio.wait_for(stop.wait(), SCAN_S)
            except TimeoutError:
                pass
