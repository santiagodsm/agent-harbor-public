"""Task 0123: owner tools for a stuck change track.

`agent-harbor dev abandon <track_id> --reason "..."` (operator CLI on the mini, owner only):

- refused for opening / evaluating / approved (a step may be calling harbor-merge right then);
  rerun on a `rejected` track it only finishes leftovers and exits 0 (resumable).
- the track goes to `rejected`, the terminal state the schema allows (there is no `abandoned`);
  `last_error` says "abandoned by the owner: <reason>". The branch, the track row, its review
  reports, approvals and tasks are all KEPT (nothing is deleted).
- an unfinished review or follow-up dev task of the track is cancelled (cancel_superseded: a late
  result is ignored); a pending owner/high-risk approval card goes stale.
- harbor-merge has no close/abandon command (open-change, record-*, evaluate, merge, create-repo,
  project-docs only), so its change_request stays `open` in harbor's records. That is harmless: a
  later track on the same branch reuses it (`_step_opening` takes the "already open" id) and
  nothing merges without fresh evidence on the exact sha. No harbor-merge change was made.
- a replan record parked on this change (`merged:<task>` / `built:<task>`) goes back to `open`
  with its park condition cleared, and the request's conversation is told once. Then
  `agent-harbor failures replan <task>` decides it again, with one fresh diagnosis allowed even if
  one already ran (task 0126, `fresh_look`); the loop guard still counts the build.

Also here: `review_env_failure(error)`: a review task that failed because of the reviewer's
environment (Claude Code version pin mismatch, binary missing), not because of the change.

CLAUDE.md Rule 1: plain code, no model, no process; nothing here calls harbor-merge.
"""

from __future__ import annotations

import os
import re

from agent_harbor.db.repository import FINAL_TASK_STATES

TERMINAL_TRACK_STATES = ("merged", "rejected")
# a pipeline step may be inside a harbor-merge call for these (advance() steps them)
IN_FLIGHT_STATES = ("opening", "evaluating", "approved")
ABANDON_PREFIX = "abandoned by the owner: "
REVIEW_ENV_PREFIX = "review_env: "
CLI_ACTOR = "cli:owner"

# runner_claude.check_version / installed_version refusals: the reviewer machine, not the change
_ENV_RES = (
    re.compile(r"claude --version reports \S+; pinned \S+"),
    re.compile(r"cannot run \S+ --version"),
    re.compile(r"\S+ --version failed \(exit"),
)


def review_env_failure(error: str | None) -> str | None:
    """The environment reason a review run failed, or None when the failure is not one."""
    text = str(error or "")
    for r in _ENV_RES:
        m = r.search(text)
        if m:
            return text[max(0, m.start()) :][:300].strip()
    return None


def agent_session() -> str | None:
    """A worker's Claude session (or any Claude Code shell) must not run owner commands. This is a
    guardrail, not a security boundary: worker sessions run as the same macOS user."""
    if os.environ.get("HARBOR_TOOLS_AGENT"):
        return f"agent session ({os.environ['HARBOR_TOOLS_AGENT']})"
    if os.environ.get("CLAUDECODE"):
        return "a Claude Code session"
    return None


def _what(db, tr) -> str:
    from agent_harbor import task_cards

    t = db.task(tr["origin_task_id"]) if tr["origin_task_id"] else None
    return task_cards.what(t["prompt"] if t is not None else None)


def _say(db, tr, text: str) -> None:
    """One line in the change's topic (the running coordinator delivers the outbox)."""
    from agent_harbor.coordinator.service import pilot_says

    conv = db.conversation(tr["conversation_id"])
    if conv is None:
        return
    db.enqueue_outbound(
        conv["chat_id"],
        conv["message_thread_id"] or None,
        pilot_says(text),  # task 0143: no task number in his view
        conv["conversation_id"],
        tr["origin_task_id"],
        "coordinator",
    )


def release_parked(db, task_ids: list[int], why: str) -> list[int]:
    """Parked replan records waiting on these tasks' build or merge go back to `open` (park condition
    cleared), each request told once. Returns the failure ids released."""
    from agent_harbor import replan as R

    conds = [f"{k}:{int(t)}" for t in task_ids for k in ("merged", "built")]
    if not conds:
        return []
    q = ",".join("?" * len(conds))
    out = []
    for rec in db.query(
        f"SELECT * FROM run_failure WHERE status='parked' AND park_condition IN ({q}) ORDER BY failure_id",
        tuple(conds),
    ):
        with db.tx() as c:
            cur = c.execute(
                "UPDATE run_failure SET status='open', next_action=NULL, park_condition=NULL, updated_at=?"
                " WHERE failure_id=? AND status='parked'",
                (db.now(), rec["failure_id"]),
            )
            if cur.rowcount != 1:
                continue
        out.append(int(rec["failure_id"]))
        R._audit(db, "release", "ok", rec["failure_id"], condition=rec["park_condition"], why=why[:200])
        # 0126: the owner handed it back, so the next replan may diagnose once more (once per record)
        R.grant_fresh(db, rec["failure_id"], f"released: {why}")
        R.say(
            db,
            rec,
            f"I stopped this request: the change it was waiting for was dropped ({why[:200]}). "
            f"It will not run by itself. `agent-harbor failures replan {rec['task_id']}` takes one "
            f"fresh look at it (or Retry on /failure {rec['failure_id']}).",
        )
    return out


def _finish(db, tr, reason: str) -> tuple[list[int], list[int], list[int]]:
    """The leftovers of an abandoned track: its unfinished review/follow-up tasks cancelled,
    pending approval cards stale, parked replan records released. Idempotent (resume)."""
    cancelled = []
    for t in db.query(
        "SELECT task_id, status FROM task WHERE track_id=? AND kind IN ('review','dev') ORDER BY task_id",
        (tr["track_id"],),
    ):
        if t["status"] not in FINAL_TASK_STATES and db.cancel_superseded(
            t["task_id"], f"change abandoned by the owner: {reason[:150]}"
        ):
            cancelled.append(int(t["task_id"]))
    stale = []
    for ap in db.approval_requests(tr["track_id"]):
        if ap["status"] in ("pending", "approved") and db.set_approval_status(
            ap["approval_id"], "stale", expect=("pending", "approved"), detail="change abandoned"
        ):
            stale.append(int(ap["approval_id"]))
    tasks = sorted({int(tr["origin_task_id"]), int(tr["head_task_id"])})
    released = release_parked(db, tasks, f"change {tr['change_id'] or '-'} on {tr['branch']} was abandoned")
    return cancelled, stale, released


def _summary(tr, head: str, cancelled, stale, released) -> str:
    return "\n".join(
        [
            head,
            f"branch {tr['branch']} kept at {tr['head_sha']}",
            f"cancelled tasks: {', '.join(map(str, cancelled)) or 'none'}",
            f"stale approvals: {', '.join(map(str, stale)) or 'none'}",
            f"released failure records: {', '.join(map(str, released)) or 'none'}",
            f"harbor-merge change {tr['change_id'] or '-'}: left open (harbor-merge has no close command)",
        ]
    )


def abandon(db, track_id: int, reason: str, actor: str = CLI_ACTOR) -> tuple[int, str]:
    """Abandon a change track. (exit code, text). Never deletes a branch or a row.

    Refused while a pipeline step may be calling harbor-merge (opening, evaluating, approved): the
    step works from a snapshot and could still move main. Rerun on a track already `rejected`, it
    finishes any leftovers (tasks, approvals, parked records) and exits 0 (resumable)."""
    reason = " ".join(str(reason or "").split())[:300]
    if not reason:
        return 2, "a --reason is required"
    tr = db.track(int(track_id))
    if tr is None:
        return 6, f"no change track {track_id}"
    if tr["state"] == "merged":
        return 4, f"track {track_id} is already merged"
    if tr["state"] in IN_FLIGHT_STATES:
        return 5, (
            f"track {track_id} is {tr['state']}: a harbor-merge step may be running on it right now. "
            "Wait for it to finish (it moves to reviewing, awaiting_approval, blocked or merged) and "
            "run this again."
        )
    if tr["state"] == "rejected":
        cancelled, stale, released = _finish(db, tr, reason)
        db.audit(
            actor,
            "change.abandon_resumed",
            "ok",
            entity=f"track:{tr['track_id']}",
            metadata={
                "reason": reason,
                "cancelled_tasks": cancelled,
                "stale_approvals": stale,
                "released_failures": released,
            },
        )
        why = tr["last_error"] or "no reason recorded"
        head = f"track {tr['track_id']}: already rejected ({why}); leftovers done"
        return 0, _summary(tr, head, cancelled, stale, released)
    if not db.update_track(
        tr["track_id"],
        expect_state=tr["state"],
        expect_head=tr["head_sha"],
        state="rejected",
        last_error=ABANDON_PREFIX + reason,
    ):
        return 5, f"track {track_id} moved meanwhile; run it again"
    cancelled, stale, released = _finish(db, tr, reason)
    db.audit(
        actor,
        "change.abandoned",
        "ok",
        entity=f"track:{tr['track_id']}",
        metadata={
            "from": tr["state"],
            "reason": reason,
            "branch": tr["branch"],
            "head": tr["head_sha"],
            "change_id": tr["change_id"],
            "cancelled_tasks": cancelled,
            "stale_approvals": stale,
            "released_failures": released,
            "harbor_merge": "no close command; change_request left open",
        },
    )
    _say(
        db,
        tr,
        f"You dropped the change “{_what(db, tr)}”: {reason}. Nothing was merged; its history is kept.",
    )
    head = f"track {tr['track_id']}: {tr['state']} -> rejected ({ABANDON_PREFIX}{reason})"
    return 0, _summary(tr, head, cancelled, stale, released)


def tracks_text(db, active_only: bool = True) -> str:
    rows = (
        db.tracks()
        if not active_only
        else [r for r in db.tracks() if r["state"] not in TERMINAL_TRACK_STATES]
    )
    if not rows:
        return "no change tracks" + (" open" if active_only else "")
    out = []
    for r in rows:
        line = (
            f"{r['track_id']}  {r['state']:<17} change {r['change_id'] or '-'}  {r['branch']} "
            f"at {(r['head_sha'] or '-')[:12]}  task {r['origin_task_id']}  "
            f"review task {r['review_task_id'] or '-'}"
        )
        if r["last_error"]:
            line += f"\n   {r['last_error'][:200]}"
        out.append(line)
    return "\n".join(out)


def cli(args) -> int:
    """cli.py `dev list | abandon <track_id> --reason "..."`."""
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database, migration_files

    if args.dv == "abandon":
        who = agent_session()
        if who is not None:
            print(f"FAIL  owner only: refused inside {who}")
            return 3
    cfg = CoordinatorConfig.from_env()
    if not cfg.db_path.is_file():
        print(f"FAIL  no database at {cfg.db_path}")
        return 1
    db = Database(cfg.db_path)
    try:
        if db.schema_version() != len(migration_files()):
            print(f"FAIL  database schema {db.schema_version()}, code expects {len(migration_files())}")
            return 1
        if args.dv == "list":
            print(tracks_text(db, active_only=not args.all))
            return 0
        code, text = abandon(db, args.track_id, args.reason)
        print(text)
        return code
    finally:
        db.close()
