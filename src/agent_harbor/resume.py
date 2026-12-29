"""Restart recovery (0143c): a run cut off by a worker or coordinator restart picks up again by
itself, unless repeating it could repeat something outside Agent Harbor.

Before 0143c every interrupted run became "needs you: outcome unknown ... /retry <n>" and the owner
had to approve the same work again (task 13852, 2026-11-17: a dev task interrupted at its
`worktree` checkpoint by a manual install). Now `Coordinator.replay` (journal replay after a
restart) and the unreplayed-reconciling path call `decide()`; when it says yes, `resume()` puts the
task back in the queue, exactly like the owner's /retry but without him:

- dev: the next lease reuses the task's own worktree and branch (runner_dev.prepare_worktree finds
  them), so the checkpoint is the code already in the worktree; the brief tells the model to
  continue from it (lease field `resumed_after_restart`). The interrupted run's Claude session id
  is not known (a dev run reports it only at the end), so the conversation itself is not resumed.
- chat: the next lease resumes the conversation's Claude session (session table, as for every
  turn) and the prompt says the earlier attempt was cut off.
- review: reruns on the same sha (verdict pushes are idempotent).

The rule (resuming is UNSAFE, so the owner is asked, when any of these holds):
1. the task is not a plain chat, dev or review task (engine steps, act/email steps, onboarding,
   previews, local and plan tasks keep the old ask: their side effects are the point of the run);
2. the journal says the interrupted process may still be alive (two runs in one worktree/session);
3. the task was already resumed automatically once (a run that keeps dying with a restart may be
   what restarts the worker, e.g. one that runs the installer);
4. evidence that an external side effect may have happened during the interrupted run, i.e.
   since its lease (`execution.leased_at`):
   a. an approval the owner gave was being carried out by this run (ask_request kind 'approval',
      answer 'approve', resumed_execution_id = this execution): mail/text send, contact change,
      mail delete, a risky command he allowed;
   b. a send approval was used (ask_request.send_used_at or engine_approval.used_at) for the task;
   c. a mail action (junk, block, unsubscribe, delete, ...) was recorded for the task, unless it
      was refused or not needed;
   d. an engine action of the task (engine_action.task_id, or result.task for older rows and the
      text-send report) was created or moved to approved/started/done/outcome_unknown since the
      lease: a reminder, calendar event, job, memory, text mute, mail junk/block, a code change...;
   e. the check itself failed (a missing table, a busy database): fail closed.
Git checkpoints (`worktree`, `claude_done`, `committed`, `pushed`, review `review_pushed`) never
block: pushing the same sha to the same branch again changes nothing. Engine actions are NOT
deduplicated across a resume (a call without a request id gets a fresh `once:<uuid>` key, and the
MCP tool makes a fresh request id per call), which is why rule 4d exists: every engine action a
turn performs is recorded with its task, and one since the lease means the owner is asked.
What a dev or chat model did with plain shell commands is not recorded anywhere and cannot be
checked; the risky hook still blocks the commands that send or delete (mail, Messages, payments).

A chat turn is also resumed only while it is still the newest turn of its conversation (rule 5):
if he wrote again or another turn started since, repeating the old one could answer out of order,
so he is asked. A resumed dev task goes back to the same worker (its worktree lives there).

The planned/unplanned nature of the restart is deliberately not part of the rule: the evidence
above is what makes a repeat unsafe, and it is the same after an install, a crash or a reboot.
"""

from __future__ import annotations

import logging
import re
import sqlite3

log = logging.getLogger("agent_harbor.resume")

# execution.error of a run that was resumed automatically; also how resumes are counted
RESUMED_MARK = "interrupted by a restart; resumed automatically"
AUTO_RESUME_MAX = 1  # rule 3: a second interruption of the same task asks the owner
LEASE_KEY = "resumed_after_restart"
CHAT_NOTE = (
    "[Agent Harbor note: your earlier attempt at this request was cut off by a restart before it "
    "finished. Check what this conversation already shows as done and continue from there; do not "
    "repeat a step that already happened.]"
)


def resumable_kind(t) -> bool:
    """Rule 1: plain chat turns, dev and review tasks."""
    kind, cap = t["kind"], t["required_capability"]
    if kind == "chat":
        return cap == "chat" and not t["capability_class"]
    return kind in ("dev", "review") and cap == kind


def auto_resumes(db, task_id: int) -> int:
    row = db.one(
        "SELECT COUNT(*) AS n FROM execution WHERE task_id=? AND error LIKE ?",
        (int(task_id), RESUMED_MARK + "%"),
    )
    return int(row["n"]) if row is not None else 0


def side_effects(db, e, t) -> list[str]:
    """Rule 4: plain reasons why the interrupted run may already have changed something outside
    Agent Harbor. Empty: nothing recorded. A failing check is itself a reason (fail closed)."""
    eid, tid, since = int(e["execution_id"]), int(t["task_id"]), e["leased_at"]
    out: list[str] = []
    checks = (
        (
            "SELECT action FROM ask_request WHERE kind='approval' AND answer_choice='approve'"
            " AND resumed_execution_id=?",
            (eid,),
            "it was carrying out something you approved{what}, which may already have happened",
        ),
        (
            "SELECT send_action AS action FROM ask_request WHERE task_id=? AND send_used_at IS NOT NULL"
            " AND send_used_at>=?",
            (tid, since),
            "a message it was approved to send may already have gone out",
        ),
        (
            "SELECT action FROM engine_approval WHERE task_id=? AND used_at IS NOT NULL AND used_at>=?",
            (tid, since),
            "a message it was approved to send may already have gone out",
        ),
        (
            "SELECT action FROM mail_action WHERE task_id=? AND created_at>=?"
            " AND outcome NOT IN ('refused','not_needed')",
            (tid, since),
            "it had started a mail action{what}",
        ),
        (
            # 0143e: engine/act.py _perform writes task_id; older rows and the text-send report
            # carry the task only in result.task. Created OR moved since the interrupted lease.
            "SELECT type AS action FROM engine_action"
            " WHERE (task_id=? OR json_extract(result, '$.task')=?)"
            " AND (created_at>=? OR updated_at>=?)"
            " AND state IN ('approved','started','done','outcome_unknown')",
            (tid, tid, since, since),
            "it had already done something on your behalf{what}",
        ),
    )
    for sql, params, text in checks:
        try:
            rows = db.query(sql, params)
        except sqlite3.Error as err:  # e: fail closed
            log.warning("restart resume: side-effect check failed (%s); asking instead", err)
            return ["I could not check whether it had already done something outside"]
        if rows:
            what = _what(rows[0]["action"])
            reason = text.format(what=f" ({what})" if what else "")
            if reason not in out:
                out.append(reason)
    return out


def _what(action) -> str:
    """A short plain name for an action column (a JSON card or a word like 'mail.send')."""
    if not action:
        return ""
    s = str(action)
    m = re.search(r'"summary"\s*:\s*"([^"]{1,80})', s)
    if m:
        return m.group(1)
    return s[:40] if re.fullmatch(r"[a-z_.]{1,40}", s) else ""


def decide(db, e, t, *, pid_alive: bool = False) -> tuple[bool, str]:
    """(resume now?, plain reason when not). `e`, `t`: the execution and task rows."""
    if not resumable_kind(t):
        return False, "this kind of work is not repeated on its own"
    if pid_alive:
        return False, "its earlier run may still be going"
    if auto_resumes(db, t["task_id"]) >= AUTO_RESUME_MAX:
        return False, "it was cut off by a restart again after I had already restarted it once"
    effects = side_effects(db, e, t)
    if effects:
        return False, "; ".join(effects)
    if t["kind"] == "chat" and newer_turn(db, t):
        return False, "you wrote again after it, so running the old request now could answer out of order"
    return True, ""


def newer_turn(db, t) -> bool:
    """Rule 5: a newer top-level chat task, or a message from him that is not part of this task, in the
    same conversation since this turn started. A failing check counts as newer (fail closed)."""
    tid, conv = int(t["task_id"]), t["conversation_id"]
    try:
        if db.one(
            "SELECT 1 FROM task WHERE conversation_id=? AND task_id>? AND kind='chat'"
            " AND spawned_by IS NULL LIMIT 1",
            (conv, tid),
        ):
            return True
        return (
            db.one(
                "SELECT 1 FROM message WHERE conversation_id=? AND direction='in'"
                " AND (task_id IS NULL OR task_id<>?) AND created_at>? AND text NOT LIKE '/%' LIMIT 1",
                (conv, tid, t["created_at"]),
            )
            is not None
        )
    except sqlite3.Error as err:
        log.warning("restart resume: newer-turn check failed (%s); asking instead", err)
        return True


def resume(db, agent_id: str, execution_id: int, checkpoint: str | None) -> bool:
    """Back to the queue (the coordinator's own /retry): the interrupted execution is `expired`
    (a late report from it is superseded), the task `queued` on the same fence (the next lease
    bumps it). False if the execution or task moved on meanwhile."""
    mark = RESUMED_MARK + (f" (last checkpoint: {str(checkpoint)[:60]})" if checkpoint else "")
    with db.tx() as c:
        e = c.execute("SELECT * FROM execution WHERE execution_id=?", (int(execution_id),)).fetchone()
        if e is None or e["agent_id"] != agent_id or e["status"] not in ("leased", "running", "reconciling"):
            return False
        t = c.execute("SELECT * FROM task WHERE task_id=?", (e["task_id"],)).fetchone()
        if (
            t is None
            or t["fence"] != e["fencing_token"]
            or t["status"] not in ("assigned", "running", "reconciling")
        ):
            return False
        now = db.now()
        c.execute(
            "UPDATE execution SET status='expired', ended_at=?, error=?, replayed_at=COALESCE(replayed_at, ?)"
            " WHERE execution_id=?",
            (now, mark, now, int(execution_id)),
        )
        c.execute(
            "UPDATE task SET status='queued', error=NULL, reconciling_since=NULL, needs_attention=0,"
            " attention_reason=NULL, attention_notified_at=NULL, updated_at=? WHERE task_id=?",
            (now, t["task_id"]),
        )
        if t["kind"] == "dev":
            # 0143e: the worktree and branch live on the machine that ran it; pin the requeue to
            # that worker identity (lanes.host_of: a lane id leases as its host)
            from agent_harbor.lanes import host_of

            c.execute(
                "UPDATE task SET target_agent=? WHERE task_id=?", (host_of(e["agent_id"]), t["task_id"])
            )
        db.audit(
            "coordinator",
            "task.resumed",
            "ok",
            entity=f"task:{t['task_id']}",
            metadata={"execution_id": int(execution_id), "checkpoint": checkpoint, "reason": "restart"},
        )
        lane = t["lane"] if "lane" in t.keys() else "batch"
        db.wake_lanes(lane)
    return True


def lease_note(c, t, fence: int, lease: dict) -> None:
    """In lease_next: a lease for a task whose previous run was resumed after a restart says so
    (dev: the brief, runner_dev.system_brief; chat: a note before the prompt, unless an answered
    question already replaced the prompt)."""
    if t["kind"] not in ("chat", "dev", "review"):
        return
    prev = c.execute(
        "SELECT error FROM execution WHERE task_id=? AND fencing_token=?", (t["task_id"], int(fence) - 1)
    ).fetchone()
    if prev is None or not str(prev["error"] or "").startswith(RESUMED_MARK):
        return
    m = re.search(r"last checkpoint: ([^)]*)\)", prev["error"])
    lease[LEASE_KEY] = {"checkpoint": m.group(1) if m else None}
    if t["kind"] == "chat" and "ask" not in lease:
        lease["prompt"] = f"{CHAT_NOTE}\n\n{lease['prompt']}"
