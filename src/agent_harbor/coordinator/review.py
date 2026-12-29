"""Phase 3: the coordinator-driven review, test and merge pipeline (ARCHITECTURE.md §7.2, §9;
ENFORCEMENT_DESIGN.md §3.4).

    dev task completes with branch + sha
      -> harbor-merge open-change, then a `review` task for a worker other than the author
         (never the author; if none is online it waits in the queue; review is never waived)
    review task completes (reviewer's worker, identity = its API token)
      -> approve + tests passed: harbor-merge record-test + record-review (harbor-merge derives
         the reviewer from the gateway owner of review/<id>-<slug> and cross-checks the token
         identity), then harbor-merge evaluate:
           low risk  -> harbor-merge merge, the topic is told the merged sha
           high risk -> a Telegram approval (originating topic + pointer in Alerts & Approvals),
                        buttons bound to approval_id + the harbor-merge action hash
      -> request_changes or failing tests: a follow-up dev task for the author on the same branch
    the author's next push resets the review: older reviews and approvals no longer count.

2026-10-27 (coding with cross-review): Shelly and Inky review each other. If the reviewer's
machine is offline (the MacBook asleep), the change WAITS: a notice in the topic says so, with an
"Approve without review" button for the owner. Pressing it shows a confirm step (risk and files
from `harbor-merge evaluate --no-review`); confirming records an owner approval in harbor's DB
(`harbor-merge record-owner-approval`: who, when, exact sha, reason "owner override", kept apart
from agent reviews), cancels the queued review task and merges through the same gate. There is
never an automatic fallback to self-review.

CLAUDE.md Rule 1: nothing here runs a model or starts a process. harbor-merge calls go through
the injected client (agent_harbor.merge_gate), which can execute only harbor-merge, and they
happen outside any database transaction; every state change afterwards is a compare-and-set,
so a push that lands in between wins.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import TYPE_CHECKING

from agent_harbor import task_cards
from agent_harbor.db.repository import parse_iso
from agent_harbor.merge_gate import MergeDenied, MergeUnavailable, action_hash
from agent_harbor.personal import SETTINGS

if TYPE_CHECKING:  # pragma: no cover
    from agent_harbor.coordinator.service import Coordinator

log = logging.getLogger("agent_harbor.review")

CALLBACK_RE = re.compile(r"ah:([0-9]{1,9}):([arcod]):([0-9a-f]{40})")
# 'o' confirms an owner override; on an owner-override confirm 'r' is its Cancel button;
# 'd' (task 0143) posts the full card (branch, commit, files, risk reasons) and decides nothing
ACTIONS = {"a": "approve", "r": "reject", "c": "request_changes", "o": "owner_confirm", "d": "details"}
# "Approve without review" on the waiting notice: track id + the exact head sha it was shown for
OVERRIDE_RE = re.compile(r"ov:([0-9]{1,9}):([0-9a-f]{40})")
HUMAN = f"telegram:{SETTINGS.telegram_user_id}"
# review task states in which the owner may still approve without review: nobody is reviewing
# (queued: waiting for the other machine; failed: the review run broke and was not retried)
OVERRIDABLE_REVIEW = ("queued", "failed")


def override_data(track_id: int, sha: str) -> str:
    data = f"ov:{int(track_id)}:{sha}"
    assert len(data.encode()) <= 64
    return data


def callback_data(approval_id: int, action: str, ahash: str) -> str:
    """Telegram callback_data (max 64 bytes): approval id, action, first 40 hex of the hash."""
    data = f"ah:{int(approval_id)}:{action}:{ahash[:40]}"
    assert len(data.encode()) <= 64
    return data


def counts_summary(rep) -> str:
    """'370 passed, 31 skipped' from a review report (row or dict); skips are shown because a
    skipped test is code nobody ran. 'counts unknown' when the summary could not be parsed."""

    def get(k):
        try:
            return rep[k]
        except (KeyError, IndexError, TypeError):
            return None

    passed, failed, skipped = get("test_passed_count"), get("test_failed_count"), get("test_skipped_count")
    if passed is None:
        return "counts unknown"
    return f"{passed} passed" + (f", {failed} failed" if failed else "") + f", {skipped or 0} skipped"


def _short(sha: str | None) -> str:
    return (sha or "-")[:12]


class ReviewPipeline:
    def __init__(self, coordinator: Coordinator):
        self.c = coordinator
        self.db = coordinator.db
        self.cfg = coordinator.cfg
        self._lock = threading.Lock()
        self._docs_lock = threading.Lock()
        self._docs_due: set[str] | None = None  # None: every project, on the first round

    @property
    def merge(self):
        return self.c.merge

    # ---- messages -------------------------------------------------------------------------------

    def _say(self, tr, text: str, alert: bool = False) -> None:
        """In the change's originating topic; optionally a pointer in Alerts & Approvals. Task 0143:
        no task number in his view (the [Details] buttons and /task <n> full keep it)."""
        from agent_harbor.coordinator.service import pilot_says

        conv = self.db.conversation(tr["conversation_id"])
        if conv is None:
            return
        self.c.reply(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            pilot_says(text),
            conv["conversation_id"],
            tr["origin_task_id"],
            reply_markup=task_cards.details_markup(tr["origin_task_id"]) if alert else None,
        )
        if alert:
            self.c.alert(conv["chat_id"], f"In {conv['title']}: {text.splitlines()[0][:300]}")

    def _name(self, tr) -> str:
        """Task 0143: the change in his words (the first sentence of its request), never a branch."""
        t = self.db.task(tr["origin_task_id"]) if tr["origin_task_id"] else None
        return "“" + task_cards.what(t["prompt"] if t is not None else None) + "”"

    def _say_buttons(self, tr, text: str, markup: dict, kind: str = "approval") -> None:
        """Like _say, with an inline keyboard (the outbox sends it with the message)."""
        from agent_harbor.coordinator.service import pilot_says

        conv = self.db.conversation(tr["conversation_id"])
        if conv is None:
            return
        self.db.enqueue_outbound(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            pilot_says(text),
            conv["conversation_id"],
            tr["origin_task_id"],
            kind,
            reply_markup=markup,
        )

    def _block(self, tr, reason: str) -> None:
        # task 0123 review: compare-and-set on the state this step read too, so a block never
        # overwrites a track the owner abandoned (rejected) or one that moved meanwhile
        if self.db.update_track(
            tr["track_id"],
            expect_state=tr["state"],
            expect_head=tr["head_sha"],
            state="blocked",
            last_error=reason[:1000],
        ):
            self.db.audit(
                "coordinator",
                "change.blocked",
                "ok",
                entity=f"track:{tr['track_id']}",
                metadata={"reason": reason[:300]},
            )
            self._say(
                tr,
                f"Needs you: the change {self._name(tr)} is stuck: "
                f"{task_cards.plain_reason(reason)[:600]}. Nothing was merged.",
                alert=True,
            )

    # ---- events from worker completions (inside the completion transaction) ---------------------

    def on_dev_complete(self, agent_id: str, info: dict) -> None:
        """A dev task pushed `commit_sha` on its branch: start (or restart) the review."""
        t = self.db.task(info["task_id"])
        p = self.db.project(t["project"]) if t is not None else None
        sha = info.get("commit_sha")
        if t is None or p is None or not sha:
            return
        repo, branch = p["gateway_repo"], t["branch"]
        tr = self.db.active_track(repo, branch)
        if tr is None:
            tid = self.db.create_track(
                p["name"], repo, branch, agent_id, t["task_id"], t["conversation_id"], sha
            )
            self.db.audit(
                "coordinator",
                "change.track",
                "ok",
                entity=f"track:{tid}",
                metadata={"branch": branch, "sha": sha, "author": agent_id},
            )
            return
        if tr["author_agent"] != agent_id:
            self._block(tr, f"{agent_id} reported a push on {branch}, which {tr['author_agent']} authored")
            return
        if tr["head_sha"] == sha:
            if tr["state"] == "changes_requested":
                self._block(tr, f"follow-up task {t['task_id']:04d} pushed nothing new on {branch}")
            return  # nothing new was pushed
        # A new push: every earlier review, test run and approval no longer counts.
        if tr["review_task_id"]:
            self.db.cancel_superseded(tr["review_task_id"], f"superseded by a new push ({_short(sha)})")
        for ap in self.db.approval_requests(tr["track_id"]):
            if ap["status"] in ("pending", "approved"):
                self.db.set_approval_status(
                    ap["approval_id"],
                    "stale",
                    expect=("pending", "approved"),
                    detail=f"branch moved to {sha}",
                )
        self.db.update_track(
            tr["track_id"],
            head_sha=sha,
            head_task_id=t["task_id"],
            state="opening",
            review_task_id=None,
            risk=None,
            last_error=None,
            waiting_notice_sha=None,
            override_sha=None,
            override_by=None,
        )
        self.db.audit(
            "coordinator",
            "change.new_push",
            "ok",
            entity=f"track:{tr['track_id']}",
            metadata={"old": tr["head_sha"], "new": sha},
        )
        self._say(
            tr,
            f"New version of {self._name(tr)}: earlier reviews and approvals no longer "
            "count; a new review follows.",
        )

    def on_dev_no_change(self, info: dict) -> None:
        """A follow-up dev task finished without pushing anything: the loop cannot progress."""
        t = self.db.task(info["task_id"])
        tr = self.db.track(t["track_id"]) if t is not None else None
        if tr is not None and tr["state"] == "changes_requested":
            self._block(tr, "the follow-up made no changes")

    def on_review_complete(
        self, agent_id: str, info: dict, ok: bool, report: dict | None, error: str | None = None
    ) -> None:
        t = self.db.task(info["task_id"])
        tr = self.db.track(t["track_id"]) if t is not None else None
        rv = (report or {}).get("review")
        if tr is not None and not ok:
            self._review_env_failed(tr, t, agent_id, error if error is not None else t["error"])
        if tr is None or not ok or not isinstance(rv, dict):
            return  # a failed review: on_complete already told the owner; /retry runs it again
        outcome = None
        if agent_id == tr["author_agent"] or agent_id == t["exclude_agent"]:
            outcome = "rejected: the reviewer is the author"
        elif rv.get("sha") != t["review_sha"]:
            outcome = "rejected: reviewed a different sha than the one assigned"
        elif (
            tr["review_task_id"] != t["task_id"] or tr["head_sha"] != rv["sha"] or tr["state"] != "reviewing"
        ):
            outcome = "stale: the branch moved after this review was assigned"
        rid = self.db.add_review_report(
            tr["track_id"], t["task_id"], info["execution_id"], agent_id, rv, outcome
        )
        self.db.audit(
            agent_id,
            "review.report",
            outcome or "accepted",
            entity=f"track:{tr['track_id']}",
            metadata={
                "report_id": rid,
                "sha": rv.get("sha"),
                "verdict": rv.get("verdict"),
                "tests_passed": bool(rv.get("tests_passed")),
            },
        )
        if outcome is None:
            self.db.update_track(
                tr["track_id"], expect_state="reviewing", expect_head=rv["sha"], state="evaluating"
            )

    def _review_env_failed(self, tr, t, agent_id: str | None, error: str | None) -> None:
        """Task 0123: the review run failed because of the reviewer's machine (Claude Code version pin
        mismatch, binary missing), not the change. The track must not sit in `reviewing` forever:
        it goes to `blocked` with last_error "review_env: task <n>: <reason>". /retry <n> on that
        review task puts it back to `reviewing` first (service.retry_text); `agent-harbor dev abandon`
        closes it; a new push restarts it. The owner is told once per review task and reason."""
        from agent_harbor import dev_admin

        why = dev_admin.review_env_failure(error)
        if why is None or tr["review_task_id"] != t["task_id"] or tr["state"] != "reviewing":
            return
        note = f"{dev_admin.REVIEW_ENV_PREFIX}task {t['task_id']}: {why}"[:1000]
        # /retry keeps last_error: the same failure of the same review task is not announced again
        already = tr["last_error"] == note
        if not self.db.update_track(
            tr["track_id"],
            expect_state="reviewing",
            expect_head=tr["head_sha"],
            state="blocked",
            last_error=note,
        ):
            return
        self.db.audit(
            "coordinator",
            "change.review_env_failed",
            "ok",
            entity=f"track:{tr['track_id']}",
            metadata={
                "review_task": t["task_id"],
                "reviewer": agent_id,
                "why": why[:200],
                "told": not already,
            },
        )
        if already:
            return  # the same machine problem on the same commit: he was told already
        from agent_harbor.coordinator.service import agent_label

        where = f" on {agent_label(agent_id)}" if agent_id else ""
        text = (
            f"The review of {self._name(tr)} could not run{where}: {why}. That is the "
            "reviewer's machine, not the change, so it is on hold; nothing was merged.\n"
            "Fix that machine, then tap Run again to review it again. Details shows how to drop "
            "the change instead."
        )
        # task 0143: the buttons act on the review task (= /retry <n>, /task <n> full); dropping
        # the review task would not drop the change, so there is no [Drop] here
        rows = task_cards.attention_markup(t["task_id"])["inline_keyboard"][0]
        markup = {"inline_keyboard": [[b for b in rows if b["text"] != "Drop"]]}
        self._say_buttons(tr, text, markup, kind="coordinator")
        conv = self.db.conversation(tr["conversation_id"])
        if conv is not None:
            self.c.alert(conv["chat_id"], f"In {conv['title']}: {text.splitlines()[0][:300]}")

    def undo_rereview(self, task_id: int) -> None:
        """The /retry was refused after rereview_before_retry moved the track: back to blocked."""
        t = self.db.task(task_id)
        if t is not None and t["track_id"]:
            self.db.update_track(t["track_id"], expect_state="reviewing", state="blocked")

    def rereview_before_retry(self, task_id: int, actor: str) -> bool:
        """/retry of a review task whose track was blocked for a review_env failure: back to
        `reviewing` on the same head (before the task is queued), so the retried run counts.
        True when the track moved."""
        from agent_harbor import dev_admin

        t = self.db.task(task_id)
        if t is None or t["kind"] != "review" or not t["track_id"]:
            return False
        tr = self.db.track(t["track_id"])
        if (
            tr is None
            or tr["state"] != "blocked"
            or tr["review_task_id"] != task_id
            or tr["head_sha"] != t["review_sha"]
            or not (tr["last_error"] or "").startswith(dev_admin.REVIEW_ENV_PREFIX)
        ):
            return False
        # last_error is kept: a repeat of the same failure is then not announced again
        if not self.db.update_track(
            tr["track_id"], expect_state="blocked", expect_head=tr["head_sha"], state="reviewing"
        ):
            return False
        self.db.audit(
            actor, "change.rereview", "ok", entity=f"track:{tr['track_id']}", metadata={"task": task_id}
        )
        return True

    # ---- the step loop (harbor-merge calls happen here, outside any transaction) ----------------

    def advance(self) -> int:
        """Move every change one step. Safe to call from the maintenance loop and after a callback
        (one runner at a time). Returns how many tracks were stepped."""
        if self.merge is None:
            return 0
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            self._expire_approvals()
            n = 0
            for tr in self.db.tracks(("opening", "evaluating", "approved")):
                try:
                    getattr(self, f"_step_{tr['state']}")(tr)
                    n += 1
                except MergeUnavailable as e:  # transient: try again on the next round
                    log.warning("track %s: %s", tr["track_id"], e)
                    self.db.update_track(tr["track_id"], expect_state=tr["state"], last_error=str(e)[:500])
            # Waiting reviews (not counted: nothing moves until the reviewer or the owner acts).
            for tr in self.db.tracks(("reviewing",)):
                try:
                    self._step_reviewing(tr)
                except MergeUnavailable as e:
                    log.warning("track %s: %s", tr["track_id"], e)
                    self.db.update_track(tr["track_id"], expect_state="reviewing", last_error=str(e)[:500])
            self._refresh_due_docs()
            return n
        finally:
            self._lock.release()

    # ---- project memory: read from the authoritative bare repo, never from a worker ------------

    def docs_due(self, project: str | None) -> None:
        """Mark a project's CONTEXT.md / DECISIONS.md for re-reading on the next round (after a
        merge, or when a worker saw a main revision the coordinator has not read yet)."""
        if not project:
            return
        with self._docs_lock:
            if self._docs_due is not None:
                self._docs_due.add(project)

    def _refresh_due_docs(self) -> None:
        with self._docs_lock:
            due = self._docs_due
            self._docs_due = set()
        names = [p["name"] for p in self.db.projects()] if due is None else sorted(due)
        for name in names:
            try:
                self.refresh_project_docs(name)
            except MergeUnavailable as e:  # transient: read again next round
                log.warning("project docs %s: %s", name, e)
                self.docs_due(name)
            except MergeDenied as e:
                log.warning("project docs %s refused: %s", name, e)

    def refresh_project_docs(self, project: str) -> int:
        """`harbor-merge project-docs <repo>` (git cat-file on the bare repo's main; Rule 1: no
        model) and store the result as the only authoritative project_document rows."""
        p = self.db.project(project)
        if p is None or self.merge is None:
            return 0
        res = self.merge.project_docs(p["gateway_repo"])
        return self.db.record_project_documents(project, res)

    def _step_opening(self, tr) -> None:
        change_id = tr["change_id"]
        if change_id is None:
            try:
                change_id = int(
                    self.merge.open_change(
                        tr["repo"], tr["branch"], tr["origin_task_id"], tr["author_agent"]
                    )["change_id"]
                )
            except MergeUnavailable:
                raise
            except MergeDenied as e:
                m = re.search(r"change ([0-9]+) already open", str(e))
                if m is None:
                    self._block(tr, f"harbor-merge refused to open the change: {e}")
                    return
                change_id = int(m.group(1))  # opened before (e.g. a crash after harbor-merge committed)
        with self.db.tx():
            cur = self.db.track(tr["track_id"])
            if cur["state"] != "opening" or cur["head_sha"] != tr["head_sha"]:
                return
            self.db.update_track(tr["track_id"], change_id=change_id)
            review_tid = self._create_review_task(self.db.track(tr["track_id"]))
            self.db.update_track(
                tr["track_id"], state="reviewing", review_task_id=review_tid, last_error=None
            )

    def _reviewer_online(self, author: str) -> str | None:
        from agent_harbor.coordinator.service import PREFERENCE

        for agent in PREFERENCE:
            if agent != author and self.c.online(agent) and self.db.has_capability(agent, "review"):
                return agent
        return None

    def expected_reviewer(self, author: str) -> str | None:
        """Who reviews this author's work: the first other worker that advertises review (online or
        not), else the first other worker at all. Shelly reviews Inky and Inky reviews Shelly."""
        from agent_harbor.coordinator.service import PREFERENCE

        others = [a for a in PREFERENCE if a != author]
        for agent in others:
            if self.db.has_capability(agent, "review"):
                return agent
        return others[0] if others else None

    def _waiting_notice(self, tr, review_tid: int) -> None:
        """The change waits for the other machine: say so, with the owner's override button."""
        from agent_harbor import agents as registry
        from agent_harbor.coordinator.service import agent_label

        who = self.expected_reviewer(tr["author_agent"])
        p = registry.profile(who)
        name = p.name if p is not None else (who or "the other worker")
        machine = p.machine if p is not None else "its machine"
        # Review M3: "asleep" only when it really is not heartbeating; an online worker that does
        # not advertise review (HARBOR_REVIEW_ENABLED off, or forced off by its start checks)
        # needs a config change, not waiting.
        if who is not None and self.c.online(who) and not self.db.has_capability(who, "review"):
            where = f" ({machine} is online, but review is not enabled there)"
        else:
            where = f" ({machine} asleep or offline)" if p is not None else " (offline)"
        text = (
            f"Waiting for {name}'s review{where} of {self._name(tr)} by "
            f"{agent_label(tr['author_agent'])}.\n"
            f"Nothing merges until {name} reviews and tests it. If you don't want to wait, you can "
            "approve it yourself without a review (you'll confirm first)."
        )
        markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "Approve without review",
                        "callback_data": override_data(tr["track_id"], tr["head_sha"]),
                    }
                ]
            ]
        }
        self._say_buttons(tr, text, markup, kind="reply")
        self.db.update_track(tr["track_id"], waiting_notice_sha=tr["head_sha"])
        self.db.audit(
            "coordinator",
            "change.waiting_review",
            "ok",
            entity=f"track:{tr['track_id']}",
            metadata={"sha": tr["head_sha"], "reviewer": who},
        )

    def _step_reviewing(self, tr) -> None:
        """A change in review: offer the owner's override confirm when he asked for it, or post the
        waiting notice once per head sha when the review is still queued and the reviewer is
        offline (it went offline after the review was assigned)."""
        if tr["override_sha"] and tr["override_sha"] == tr["head_sha"]:
            self._offer_override(tr)
            return
        rt = self.db.task(tr["review_task_id"]) if tr["review_task_id"] else None
        if rt is not None and rt["status"] == "failed":
            # task 0123: a review that failed on its machine before this code ran (track 1, 10-30)
            last = self.db.one(
                "SELECT agent_id FROM execution WHERE task_id=? ORDER BY execution_id DESC LIMIT 1",
                (rt["task_id"],),
            )
            self._review_env_failed(tr, rt, last["agent_id"] if last else None, rt["error"])
            return
        if rt is None or rt["status"] != "queued" or tr["waiting_notice_sha"] == tr["head_sha"]:
            return
        if self._reviewer_online(tr["author_agent"]) is None:
            self._waiting_notice(tr, rt["task_id"])

    def _offer_override(self, tr) -> None:
        """The owner pressed "Approve without review": show what would merge (harbor-merge evaluate
        --no-review: risk, risk reasons, files, action hash) and ask him to confirm."""
        from agent_harbor.coordinator.service import agent_label

        sha = tr["head_sha"]
        try:
            ev = self.merge.evaluate(tr["repo"], tr["branch"], sha, no_review=True)
        except MergeUnavailable:
            raise
        except MergeDenied as e:
            self.db.update_track(
                tr["track_id"], expect_state="reviewing", override_sha=None, override_by=None
            )
            self._say(
                tr,
                f"Can't approve {self._name(tr)} without review: the merge gate refused ({e}). "
                "Nothing was merged; the change still waits for its review.",
            )
            return
        if ev.get("action_hash") != action_hash(tr["repo"], tr["branch"], sha) or ev.get("sha") != sha:
            self.db.update_track(
                tr["track_id"], expect_state="reviewing", override_sha=None, override_by=None
            )
            self._say(tr, "harbor-merge evaluated a different action; nothing was merged.")
            return
        with self.db.tx():
            cur = self.db.track(tr["track_id"])
            if cur["state"] != "reviewing" or cur["head_sha"] != sha or cur["override_sha"] != sha:
                return
            self.db.update_track(cur["track_id"], override_sha=None, override_by=None)
            if self.db.approval_requests(cur["track_id"], "pending"):
                return  # a confirm is already waiting
            files = list(ev.get("files") or [])
            reasons = list(ev.get("risk_reasons") or [])
            aid = self.db.create_approval_request(
                cur, sha, ev["action_hash"], reasons, files, self.cfg.approval_ttl_s, kind="owner_override"
            )
            risk = ev.get("risk") or "?"
            # task 0143: plain words; branch, commit, files and reasons are behind [Details]
            text = (
                f"Merge {self._name(cur)} by {agent_label(cur['author_agent'])} without a review? No "
                f"agent reviewed or tested it ({risk} risk, {len(files)} file"
                f"{'s' if len(files) != 1 else ''}). Merge records that you approved this exact "
                "version, once, and cancels the waiting review. Details shows the files and why."
            )
            markup = {
                "inline_keyboard": [
                    [
                        {
                            "text": "Merge without review",
                            "callback_data": callback_data(aid, "o", ev["action_hash"]),
                        },
                        {"text": "Cancel", "callback_data": callback_data(aid, "r", ev["action_hash"])},
                    ],
                    [{"text": "Details", "callback_data": callback_data(aid, "d", ev["action_hash"])}],
                ]
            }
            self._say_buttons(cur, text, markup)
            self.db.audit(
                "coordinator",
                "approval.owner_override_offered",
                "ok",
                entity=f"approval:{aid}",
                metadata={
                    "track": cur["track_id"],
                    "sha": sha,
                    "risk": risk,
                    "action_hash": ev["action_hash"],
                },
            )

    def _create_review_task(self, tr) -> int:
        from agent_harbor.coordinator.service import agent_label

        sha, branch = tr["head_sha"], tr["branch"]
        prompt = (
            f"Review {branch} at {sha} on {tr['project']} (change {tr['change_id']}, round {tr['round']}, "
            f"author {tr['author_agent']})."
        )
        tid = self.db.create_task(
            tr["conversation_id"],
            prompt,
            None,
            kind="review",
            project=tr["project"],
            branch=branch,
            exclude_agent=tr["author_agent"],
            track_id=tr["track_id"],
            review_sha=sha,
            parent_task_id=tr["head_task_id"],
        )
        self.db.audit(
            "coordinator",
            "task.create",
            "ok",
            entity=f"task:{tid}",
            metadata={"kind": "review", "track": tr["track_id"], "sha": sha, "excluded": tr["author_agent"]},
        )
        who = self._reviewer_online(tr["author_agent"])
        if who:
            self._say(
                tr,
                f"The code for {self._name(tr)} is written; {agent_label(who)} reviews and tests it "
                "now (never the author).",
            )
        else:
            # The other machine is offline (e.g. the MacBook asleep): the change waits, never a
            # self-review; the owner may approve it himself without review (owner override).
            self._waiting_notice(tr, tid)
        return tid

    def _step_evaluating(self, tr) -> None:
        from agent_harbor.coordinator.service import agent_label

        rep = self.db.review_report_for_task(tr["review_task_id"])
        sha, repo, branch = tr["head_sha"], tr["repo"], tr["branch"]
        if rep is None or rep["sha"] != sha:
            self._block(tr, "no review report for the current head")
            return
        reviewer = rep["agent_id"]
        findings = json.loads(rep["findings"] or "[]")
        if not (rep["verdict"] == "approve" and rep["tests_passed"]):
            self.db.set_report_outcome(rep["report_id"], "changes_requested")
            why = "requested changes" if rep["verdict"] != "approve" else "approved, but the tests failed"
            self._request_changes(tr, f"{agent_label(reviewer)} {why}", rep, findings)
            return
        if not rep["review_branch_pushed"]:
            self._block(tr, f"{agent_label(reviewer)} approved but did not publish {rep['review_branch']}")
            return
        try:
            self.merge.record_test(
                repo,
                branch,
                sha,
                True,
                rep["test_command"] or "",
                reviewer,
                rep["test_output_hash"],
                {k: rep[f"test_{k}_count"] for k in ("passed", "failed", "skipped")},
            )
            self.merge.record_review(
                repo, branch, sha, "approve", reviewer, _findings_text(findings, rep["summary"])
            )
            ev = self.merge.evaluate(repo, branch, sha)
        except MergeUnavailable:
            raise
        except MergeDenied as e:
            self.db.set_report_outcome(rep["report_id"], f"denied: {e}")
            if self.db.track(tr["track_id"])["head_sha"] != sha:
                return
            if "rebase required" in str(e):
                self._sync_main(tr, str(e))
            else:
                self._block(tr, f"harbor-merge refused the review evidence: {e}")
            return
        self.db.set_report_outcome(rep["report_id"], "recorded")
        if ev.get("action_hash") != action_hash(repo, branch, sha) or ev.get("sha") != sha:
            self._block(tr, "harbor-merge evaluate returned a different action than the one reviewed")
            return
        self._say(
            tr,
            f"{agent_label(reviewer)} approved {self._name(tr)} and the tests passed "
            f"({counts_summary(rep)}).",
        )
        if ev.get("risk") == "low":
            self._merge(tr, sha, "low", reviewer)
        else:
            self._request_approval(tr, sha, ev, reviewer, counts_summary(rep))

    def _merge(self, tr, sha: str, risk: str, reviewer: str, approval=None) -> None:
        from agent_harbor.coordinator.service import agent_label

        # task 0123 review: the step works from a snapshot; re-read before moving main
        cur = self.db.track(tr["track_id"])
        if cur is None or cur["state"] != tr["state"] or cur["head_sha"] != sha:
            log.info("track %s moved before the merge; not merging", tr["track_id"])
            return
        try:
            res = self.merge.merge(tr["repo"], tr["branch"], sha)
        except MergeUnavailable:
            raise
        except MergeDenied as e:
            if approval is not None:
                self.db.set_approval_status(
                    approval["approval_id"], "failed", expect="approved", detail=str(e)[:500]
                )
            if self.db.track(tr["track_id"])["head_sha"] != sha:
                return
            if "rebase required" in str(e):
                self._sync_main(tr, str(e))
            else:
                self._block(tr, f"merge refused by harbor-merge: {e}")
            return
        self.docs_due(tr["project"])  # main moved: re-read CONTEXT.md / DECISIONS.md next round
        with self.db.tx():
            if not self.db.update_track(
                tr["track_id"],
                expect_state=tr["state"],
                expect_head=sha,
                state="merged",
                merged_sha=sha,
                risk=risk,
                last_error=None,
            ):
                # main DID move (harbor-merge said so): record the fact, loudly, never hide it
                moved = self.db.track(tr["track_id"])
                self.db.update_track(tr["track_id"], state="merged", merged_sha=sha, risk=risk)
                self.db.audit(
                    "coordinator",
                    "change.merge_state_conflict",
                    "warning",
                    entity=f"track:{tr['track_id']}",
                    metadata={
                        "expected": tr["state"],
                        "found": moved["state"] if moved else None,
                        "sha": sha,
                    },
                )
            if approval is not None:
                self.db.set_approval_status(approval["approval_id"], "merged", expect="approved")
            self.db.audit(
                "coordinator",
                "change.merged",
                "ok",
                entity=f"track:{tr['track_id']}",
                metadata={
                    "sha": sha,
                    "previous_main": res.get("previous_main"),
                    "risk": risk,
                    "reviewer": reviewer,
                    "approval": approval["approval_id"] if approval else None,
                },
            )
            if approval is not None and approval["kind"] == "owner_override":
                self._say(
                    tr,
                    f"Merged {self._name(tr)} (you approved it without an agent review or tests). "
                    "Nothing is deployed yet.",
                )
                return
            how = "approved by Owner" if approval is not None else "merged automatically"
            rep = self.db.review_report_for_task(tr["review_task_id"])
            tests = counts_summary(rep) if rep is not None and rep["sha"] == sha else "counts unknown"
            self._say(
                tr,
                f"Merged {self._name(tr)} ({how}; reviewed and tested by {agent_label(reviewer)}: "
                f"{tests}). Nothing is deployed yet.",
            )

    def _request_approval(self, tr, sha: str, ev: dict, reviewer: str, tests: str = "counts unknown") -> None:
        from agent_harbor.coordinator.service import agent_label, pilot_says

        with self.db.tx():
            cur = self.db.track(tr["track_id"])
            if cur["state"] != "evaluating" or cur["head_sha"] != sha:
                return
            aid = self.db.create_approval_request(
                cur,
                sha,
                ev["action_hash"],
                list(ev.get("risk_reasons") or []),
                list(ev.get("files") or []),
                self.cfg.approval_ttl_s,
            )
            self.db.update_track(tr["track_id"], state="awaiting_approval", risk="high")
            files = list(ev.get("files") or [])
            # task 0143: plain words in his view; branch, commit, files and risk reasons are one
            # tap away ([Details]); the buttons stay bound to approval id + action hash
            text = (
                f"Ready to merge {self._name(tr)} into {cur['project']}. {agent_label(reviewer)} "
                f"reviewed it and the tests passed ({tests}). It touches {len(files)} file"
                f"{'s' if len(files) != 1 else ''}, including parts that always need your OK.\n"
                "Approve merges exactly this version, once. Details shows the files and why."
            )
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "Approve", "callback_data": callback_data(aid, "a", ev["action_hash"])},
                        {"text": "Reject", "callback_data": callback_data(aid, "r", ev["action_hash"])},
                    ],
                    [
                        {
                            "text": "Request changes",
                            "callback_data": callback_data(aid, "c", ev["action_hash"]),
                        },
                        {"text": "Details", "callback_data": callback_data(aid, "d", ev["action_hash"])},
                    ],
                ]
            }
            conv = self.db.conversation(cur["conversation_id"])
            self.db.enqueue_outbound(
                conv["chat_id"],
                conv["message_thread_id"] or None,
                pilot_says(text),
                conv["conversation_id"],
                cur["origin_task_id"],
                "approval",
                reply_markup=markup,
            )
            self.c.alert(
                conv["chat_id"],
                f"A merge waits for your OK in {conv['title']}: {self._name(cur)}.",
            )
            self.db.audit(
                "coordinator",
                "approval.request",
                "ok",
                entity=f"approval:{aid}",
                metadata={"track": cur["track_id"], "sha": sha, "action_hash": ev["action_hash"]},
            )

    def _step_approved(self, tr) -> None:
        aps = [a for a in self.db.approval_requests(tr["track_id"], "approved")]
        if not aps:
            self._block(tr, "approved state without an approval")
            return
        ap = aps[-1]
        sha = tr["head_sha"]
        if ap["sha"] != sha:
            self.db.set_approval_status(ap["approval_id"], "stale", expect="approved", detail="branch moved")
            self._block(
                tr,
                f"approval #{ap['approval_id']} is for {_short(ap['sha'])}, the branch is at {_short(sha)}",
            )
            return
        remaining = (parse_iso(ap["expires_at"]) - self.db.clock()).total_seconds()
        if remaining <= 0:
            self.db.set_approval_status(ap["approval_id"], "expired", expect="approved")
            self._block(tr, f"approval #{ap['approval_id']} expired before the merge ran")
            return
        owner = ap["kind"] == "owner_override"
        # Review M1: a merge retried after a transient failure (MergeUnavailable after the record
        # step) reuses the harbor row already recorded for this approval request instead of
        # writing a second one; harbor-merge still checks that it is unconsumed and unexpired.
        if ap["harbor_approval_id"] is None:
            try:
                if owner:  # no agent review: the owner's own approval is the evidence (separate table)
                    rec = self.merge.record_owner_approval(
                        tr["repo"], tr["branch"], sha, ap["decided_by"], max(60, int(remaining))
                    )
                    rec = {"approval_id": rec["owner_approval_id"]}
                else:
                    rec = self.merge.record_approval(
                        tr["repo"], tr["branch"], sha, ap["decided_by"], max(60, int(remaining))
                    )
            except MergeUnavailable:
                raise
            except MergeDenied as e:
                self.db.set_approval_status(
                    ap["approval_id"], "failed", expect="approved", detail=str(e)[:500]
                )
                self._block(tr, f"harbor-merge refused the approval: {e}")
                return
            self.db.set_approval_status(
                ap["approval_id"], "approved", expect="approved", harbor_approval_id=int(rec["approval_id"])
            )
        if owner:
            risk = "high" if json.loads(ap["risk_reasons"] or "[]") else "low"
            self._merge(tr, sha, risk, ap["decided_by"], approval=self.db.approval_request(ap["approval_id"]))
            return
        rep = self.db.review_report_for_task(tr["review_task_id"])
        self._merge(
            tr,
            sha,
            "high",
            rep["agent_id"] if rep else "?",
            approval=self.db.approval_request(ap["approval_id"]),
        )

    def _request_changes(self, tr, why: str, rep, findings: list) -> None:
        from agent_harbor.coordinator.service import agent_label

        with self.db.tx():
            cur = self.db.track(tr["track_id"])
            if cur["head_sha"] != tr["head_sha"] or cur["state"] not in ("evaluating", "awaiting_approval"):
                return
            if cur["round"] >= self.cfg.max_review_rounds:
                self._block(cur, f"{why} after {cur['round']} review rounds")
                return
            lines = [
                f"Follow-up on branch {cur['branch']} (review round {cur['round'] + 1}): {why} on "
                f"commit {cur['head_sha']}. Address every point below in this worktree; the worker pushes "
                "the branch again and a new independent review follows.",
            ]
            for f in findings[:30]:
                where = f.get("file") or ""
                if where and f.get("line"):
                    where += f":{f['line']}"
                lines.append(
                    f"- [{f.get('severity', 'note')}] {where + ': ' if where else ''}{f.get('message', '')}"
                )
            if rep is not None and not rep["tests_passed"]:
                lines.append(
                    f"- The test command `{rep['test_command']}` failed (exit {rep['test_exit_code']})."
                )
            if rep is not None and rep["summary"]:
                lines.append(f"Reviewer summary: {rep['summary'][:2000]}")
            prompt = "\n".join(lines)[:8000]
            fid = self.db.create_task(
                cur["conversation_id"],
                prompt,
                cur["author_agent"],
                kind="dev",
                project=cur["project"],
                branch=cur["branch"],
                track_id=cur["track_id"],
                parent_task_id=cur["head_task_id"],
            )
            self.db.update_track(cur["track_id"], state="changes_requested", round=cur["round"] + 1)
            self.db.audit(
                "coordinator",
                "change.changes_requested",
                "ok",
                entity=f"track:{cur['track_id']}",
                metadata={"follow_up": fid, "findings": len(findings), "why": why[:200]},
            )
            shown = "\n".join(lines[1:6])
            self._say(
                cur,
                f"{why} on {self._name(cur)}.\n{shown}\nThe author, {agent_label(cur['author_agent'])}, "
                "fixes it next.",
            )

    def _sync_main(self, tr, why: str) -> None:
        """main advanced after this branch was cut (e.g. another change merged first): the author's
        worker merges main into the branch (mechanically, no model run, no force-push) and pushes;
        that new commit is reviewed and tested again from scratch (ARCHITECTURE.md §7.3)."""
        from agent_harbor.coordinator.service import agent_label

        with self.db.tx():
            cur = self.db.track(tr["track_id"])
            if cur["head_sha"] != tr["head_sha"] or cur["state"] not in ("evaluating", "approved"):
                return
            prompt = (
                f"Bring {cur['branch']} up to date: main advanced after commit {cur['head_sha']} was "
                f"reviewed ({why[:300]}). The worker merges main into the branch and pushes; a new "
                "independent review follows."
            )
            fid = self.db.create_task(
                cur["conversation_id"],
                prompt,
                cur["author_agent"],
                kind="dev",
                project=cur["project"],
                branch=cur["branch"],
                track_id=cur["track_id"],
                parent_task_id=cur["head_task_id"],
                sync_main=True,
            )
            self.db.update_track(cur["track_id"], state="changes_requested", last_error=None)
            self.db.audit(
                "coordinator",
                "change.sync_main",
                "ok",
                entity=f"track:{cur['track_id']}",
                metadata={"follow_up": fid},
            )
            self._say(
                cur,
                f"Other changes landed first, so {self._name(cur)} is not merged yet. "
                f"{agent_label(cur['author_agent'])} brings it up to date, then it is reviewed and "
                "tested again.",
            )

    def _expire_approvals(self) -> None:
        for ap in self.db.expired_approvals():
            if not self.db.set_approval_status(ap["approval_id"], "expired", expect="pending"):
                continue
            tr = self.db.track(ap["track_id"])
            self.db.audit("coordinator", "approval.expired", "ok", entity=f"approval:{ap['approval_id']}")
            if ap["kind"] == "owner_override":
                if tr is not None and tr["state"] == "reviewing":
                    self._say(
                        tr,
                        f"Your approve-without-review of {self._name(tr)} expired; nothing "
                        "merged. The change still waits for its review.",
                    )
                continue
            if tr is not None and self.db.update_track(
                tr["track_id"],
                expect_state="awaiting_approval",
                state="blocked",
                last_error="approval expired",
            ):
                self._say(
                    tr,
                    f"The merge approval for {self._name(tr)} expired; nothing was merged. A new "
                    "version starts a new review and approval.",
                    alert=True,
                )

    # ---- Telegram approval buttons -------------------------------------------------------------

    def approval_callback(
        self, user_id: int | None, chat_id: int | None, chat_type: str | None, data: str | None
    ) -> tuple[str, bool]:
        """Validate and record one button press. Returns (answer text, whether to run the pipeline).
        Re-validates the user and the private chat (the gateway already did), the approval id, the
        action hash against the exact (repo, branch, sha), single use, expiry and the branch tip."""
        actor = f"telegram:{user_id}"
        if user_id != self.cfg.authorized_user_id or chat_type != "private" or chat_id != user_id:
            self.db.audit(
                actor, "approval.callback", "rejected", metadata={"reason": "user or chat not allowed"}
            )
            return "Not allowed.", False
        ov = OVERRIDE_RE.fullmatch(data or "")
        if ov is not None:
            return self._override_pressed(actor, int(ov.group(1)), ov.group(2))
        m = CALLBACK_RE.fullmatch(data or "")
        if m is None:
            self.db.audit(actor, "approval.callback", "rejected", metadata={"reason": "unknown button"})
            return "Unknown button.", False
        aid, act, hprefix = int(m.group(1)), ACTIONS[m.group(2)], m.group(3)
        if act == "details":  # task 0143: read-only, any state; the hash still has to match
            return self._details(actor, aid, hprefix), False
        with self.db.tx():
            ap = self.db.approval_request(aid)
            if ap is None:
                self.db.audit(
                    actor,
                    "approval.callback",
                    "rejected",
                    entity=f"approval:{aid}",
                    metadata={"reason": "no such approval"},
                )
                return "Unknown approval.", False
            ent = f"approval:{aid}"
            expected = action_hash(ap["repo"], ap["branch"], ap["sha"])
            if ap["action_hash"] != expected or not expected.startswith(hprefix):
                self.db.audit(
                    actor, "approval.callback", "rejected", entity=ent, metadata={"reason": "hash mismatch"}
                )
                return "This button does not match the approval; nothing done.", False
            if ap["status"] != "pending":
                self.db.audit(
                    actor,
                    "approval.callback",
                    "rejected",
                    entity=ent,
                    metadata={"reason": f"already {ap['status']}", "action": act},
                )
                return f"This approval is already {ap['status']}; buttons work once.", False
            tr = self.db.track(ap["track_id"])
            if self.db.now() >= ap["expires_at"]:
                self.db.set_approval_status(aid, "expired")
                self.db.audit(
                    actor, "approval.callback", "rejected", entity=ent, metadata={"reason": "expired"}
                )
                if tr is not None:
                    self.db.update_track(
                        tr["track_id"],
                        expect_state="awaiting_approval",
                        state="blocked",
                        last_error="approval expired",
                    )
                return "This approval expired; nothing merged.", False
            kind = ap["kind"]
            allowed_acts = (
                ("owner_confirm", "reject")
                if kind == "owner_override"
                else ("approve", "reject", "request_changes")
            )
            if act not in allowed_acts:
                self.db.audit(
                    actor, "approval.callback", "rejected", entity=ent, metadata={"reason": "wrong button"}
                )
                return "This button does not match the approval; nothing done.", False
            if kind == "owner_override":
                return self._override_decided(actor, ap, tr, act, now=self.db.now())
            if tr is None or tr["head_sha"] != ap["sha"] or tr["state"] != "awaiting_approval":
                self.db.set_approval_status(aid, "stale", detail="branch moved or change no longer waiting")
                self.db.audit(
                    actor, "approval.callback", "rejected", entity=ent, metadata={"reason": "stale"}
                )
                return "This approval is stale (a newer version exists); nothing merged.", False
            now = self.db.now()
            if act == "approve":
                self.db.set_approval_status(aid, "approved", decided_at=now, decided_by=actor)
                self.db.update_track(tr["track_id"], expect_state="awaiting_approval", state="approved")
                self.db.audit(actor, "approval.approve", "ok", entity=ent, metadata={"sha": ap["sha"]})
                self._say(tr, f"You approved {self._name(tr)}; merging.")
                return "Approved; merging.", True
            if act == "reject":
                self.db.set_approval_status(aid, "rejected", decided_at=now, decided_by=actor)
                self.db.update_track(tr["track_id"], expect_state="awaiting_approval", state="rejected")
                self.db.audit(actor, "approval.reject", "ok", entity=ent, metadata={"sha": ap["sha"]})
                self._say(tr, f"You rejected {self._name(tr)}; it is not merged.")
                return "Rejected; nothing merged.", False
            self.db.set_approval_status(aid, "changes_requested", decided_at=now, decided_by=actor)
            self.db.audit(actor, "approval.request_changes", "ok", entity=ent, metadata={"sha": ap["sha"]})
            rep = self.db.review_report_for_task(tr["review_task_id"])
            findings = json.loads(rep["findings"] or "[]") if rep is not None else []
            self._request_changes(tr, "Owner requested changes", rep, findings)
            return "Changes requested; the author fixes it next.", False

    def _details(self, actor: str, aid: int, hprefix: str) -> str:
        """Task 0143: the full merge card (what the plain card leaves out), posted in its topic."""
        from agent_harbor.coordinator.service import pilot_says, task_tag

        ap = self.db.approval_request(aid)
        if ap is None or not str(ap["action_hash"]).startswith(hprefix):
            self.db.audit(actor, "approval.details", "rejected", metadata={"reason": "unknown approval"})
            return "Unknown approval."
        tr = self.db.track(ap["track_id"])
        conv = self.db.conversation(tr["conversation_id"]) if tr is not None else None
        if conv is None:
            return "Unknown approval."
        files = json.loads(ap["files"] or "[]")
        reasons = json.loads(ap["risk_reasons"] or "[]")
        shown = "\n".join(f"  {f}" for f in files[:30]) + (
            f"\n  … and {len(files) - 30} more" if len(files) > 30 else ""
        )
        text = (
            f"Merge approval #{aid} ({ap['status']})\n"
            f"Project: {tr['project']}\n"
            f"Task: {task_tag(tr['origin_task_id'])} (change {tr['change_id']}, review task "
            f"{task_tag(tr['review_task_id']) if tr['review_task_id'] else '-'})\n"
            f"Branch: {ap['branch']}\n"
            f"Commit: {ap['sha']}\n"
            f"Files changed ({len(files)}):\n{shown}\n"
            "Why it needs your OK:\n" + "\n".join(f"  {r}" for r in reasons[:10]) + "\n"
            f"Expires: {ap['expires_at'][:16].replace('T', ' ')} UTC\n"
            f"Action hash: {ap['action_hash'][:16]}…"
        )
        self.c.reply(
            conv["chat_id"], conv["message_thread_id"] or None, pilot_says(text), conv["conversation_id"],
            tr["origin_task_id"],
        )
        self.db.audit(actor, "approval.details", "ok", entity=f"approval:{aid}")
        return "Details posted below."

    # ---- owner override: "Approve without review" ---------------------------------------------

    def _override_pressed(self, actor: str, track_id: int, sha: str) -> tuple[str, bool]:
        """Step 1 of 2: the owner pressed "Approve without review" on the waiting notice. Nothing is
        approved yet: the next pipeline round asks harbor-merge what would merge and posts the
        confirm step (risk + files). The caller already checked the user id and private chat."""
        with self.db.tx():
            tr = self.db.track(track_id)
            ent = f"track:{track_id}"
            if tr is None or tr["head_sha"] != sha or tr["state"] != "reviewing":
                self.db.audit(
                    actor,
                    "approval.override_press",
                    "rejected",
                    entity=ent,
                    metadata={"reason": "stale", "sha": sha},
                )
                return "This change moved on (new push, reviewed or closed); nothing done.", False
            rt = self.db.task(tr["review_task_id"]) if tr["review_task_id"] else None
            if rt is not None and rt["status"] not in OVERRIDABLE_REVIEW:
                self.db.audit(
                    actor,
                    "approval.override_press",
                    "rejected",
                    entity=ent,
                    metadata={"reason": f"review {rt['status']}"},
                )
                return "The review already started; wait for its verdict.", False
            pending = self.db.approval_requests(track_id, "pending")
            if pending:
                return f"Confirm #{pending[-1]['approval_id']} is already waiting in the topic.", False
            self.db.update_track(
                track_id, expect_state="reviewing", expect_head=sha, override_sha=sha, override_by=actor
            )
            self.db.audit(actor, "approval.override_press", "ok", entity=ent, metadata={"sha": sha})
        return "Checking the change; a confirm message follows.", True

    def _override_decided(self, actor: str, ap, tr, act: str, now: str) -> tuple[str, bool]:
        """Step 2 of 2 (inside the callback transaction): Merge without review, or Cancel."""
        aid, ent = ap["approval_id"], f"approval:{ap['approval_id']}"
        if act == "reject":
            self.db.set_approval_status(aid, "rejected", decided_at=now, decided_by=actor, detail="cancelled")
            self.db.audit(
                actor, "approval.owner_override_cancel", "ok", entity=ent, metadata={"sha": ap["sha"]}
            )
            return "Cancelled; the change keeps waiting for its review.", False
        if tr is None or tr["head_sha"] != ap["sha"] or tr["state"] != "reviewing":
            self.db.set_approval_status(aid, "stale", detail="branch moved or change no longer waiting")
            self.db.audit(actor, "approval.callback", "rejected", entity=ent, metadata={"reason": "stale"})
            return "This is stale (the change moved on); nothing merged.", False
        rt = self.db.task(tr["review_task_id"]) if tr["review_task_id"] else None
        if rt is not None and rt["status"] not in OVERRIDABLE_REVIEW:
            # the reviewer woke up and took it: its verdict decides, not an override
            self.db.set_approval_status(aid, "stale", detail=f"review {rt['status']}")
            self.db.audit(
                actor,
                "approval.callback",
                "rejected",
                entity=ent,
                metadata={"reason": f"review {rt['status']}"},
            )
            return "The review already started; wait for its verdict. Nothing merged.", False
        if rt is not None:
            self.db.cancel_superseded(rt["task_id"], "owner override: Owner approved without review")
        self.db.set_approval_status(aid, "approved", decided_at=now, decided_by=actor)
        self.db.update_track(
            tr["track_id"], expect_state="reviewing", state="approved", override_sha=None, override_by=None
        )
        self.db.audit(
            actor,
            "approval.owner_override",
            "ok",
            entity=ent,
            metadata={"sha": ap["sha"], "reason": "owner override"},
        )
        self._say(
            tr,
            f"You approved {self._name(tr)} WITHOUT a review (owner override); merging.",
        )
        return "Approved without review; merging.", True


def _findings_text(findings: list, summary: str | None) -> str:
    out = [summary or ""]
    for f in findings[:50]:
        out.append(f"[{f.get('severity', 'note')}] {f.get('file') or ''} {f.get('message', '')}".strip())
    return "\n".join(x for x in out if x)[:20000]
