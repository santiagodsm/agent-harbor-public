"""Folder projects codable (task 0039, night 1 W7): turn a /projects folder into a harbor repo.

Flow (the coordinator routes and calls the merge door; it never touches the folder itself and
never runs a model, CLAUDE.md Rule 1):

1. The owner presses [Make codable] in a folder topic (or sends `/codable [test command]` there).
   Only Mac mini folders under HomeData/Projects (NIGHT_PLAN Q4: MacBook folders deferred).
2. A check task for the folder's worker (required capability `onboard`; the lease carries
   `onboard` = phase "check"): git repo at its own top level, on a clean `main`, nothing in
   progress, no code-running git config, secret scan of every blob reachable from main, test
   command detected (worker/folder_check.py). Read-only.
3. The coordinator posts what it found with [Make codable] / [Cancel] (the second press is the
   confirm: the folder's remotes are about to change).
4. Confirm -> `harbor-merge create-repo <repo>` through the coordinator-merge door (new bare repo
   with the same hooks/permissions/ACLs as the existing ones).
5. A publish task on the worker: the same checks again (main must still be the confirmed sha),
   push main as `task/onboard-<id>` with the worker's gateway key, origin -> gateway.
6. `harbor-merge create-repo <repo> --seed-branch task/onboard-<id> --seed-sha <sha>`: main is
   created once from that branch (the folder's own existing history, imported without review;
   every later change goes through /dev, review and harbor-merge). Then the project is
   registered (home agent Shelly) and the folder topic is bound to it.

Any refusal stops the attempt with the reason, in the folder's topic. Steps 4 and 6 run in the
review pipeline round (a thread, never in the event loop and never inside a transaction).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3

from agent_harbor.agents import pilot_says
from agent_harbor.merge_gate import MergeDenied, MergeUnavailable

log = logging.getLogger("agent_harbor.coordinator.folder_onboard")

CALLBACK_PREFIX = "fo:"
CALLBACK_RE = re.compile(r"fo:(mk|go|no):([0-9]{1,9})")
MINI = "mini-worker"
CAPABILITY = "onboard"
LIVE_STATES = ("checking", "ready", "creating", "publishing", "seeding")
REPO_MAX = 63
_TEST_CMD_OK = re.compile(r"[ -~]{1,200}")  # one printable ASCII line


def is_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(CALLBACK_PREFIX)


def repo_name_for(folder: str) -> str | None:
    """Folder name -> harbor repo name: lowercase, every run of other characters becomes one
    dash, no leading/trailing dash, at most 63 (harbor-merge's CREATE_NAME_RE)."""
    s = re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")[:REPO_MAX].rstrip("-")
    return s or None


def make_codable_markup(binding_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "Make codable", "callback_data": f"fo:mk:{int(binding_id)}"}]]}


def onboard_lease(c: sqlite3.Connection, task_id: int) -> dict | None:
    """The `onboard` part of a lease (called inside lease_next's transaction)."""
    r = c.execute(
        "SELECT * FROM folder_onboard WHERE (check_task_id=? AND state='checking')"
        " OR (publish_task_id=? AND state='publishing')",
        (task_id, task_id),
    ).fetchone()
    if r is None:
        return None
    phase = "check" if r["check_task_id"] == task_id and r["state"] == "checking" else "publish"
    out = {
        "onboard_id": r["onboard_id"],
        "phase": phase,
        "path": r["path"],
        "repo": r["repo"],
        "branch": r["branch"],
    }
    if phase == "publish":
        out["main_sha"] = r["main_sha"]
    return out


class FolderOnboarding:
    def __init__(self, coordinator):
        self.c = coordinator

    @property
    def db(self):
        return self.c.db

    # ---- helpers -------------------------------------------------------------------------------

    def _row(self, onboard_id: int):
        return self.db.one("SELECT * FROM folder_onboard WHERE onboard_id=?", (onboard_id,))

    def _set(self, onboard_id: int, **fields) -> None:
        fields["updated_at"] = self.db.now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.db.tx() as c:
            c.execute(f"UPDATE folder_onboard SET {cols} WHERE onboard_id=?", (*fields.values(), onboard_id))

    def _say(self, row, text: str, markup: dict | None = None) -> None:
        self.db.enqueue_outbound(
            row["chat_id"],
            row["message_thread_id"] or None,
            pilot_says(text),
            None,
            None,
            "coordinator",
            reply_markup=markup,
        )

    def _stop(self, row, reason: str, actor: str = "coordinator") -> None:
        self._set(row["onboard_id"], state="stopped", reason=reason[:1000])
        self.db.audit(
            actor,
            "folder.onboard",
            "stopped",
            entity=f"folder_onboard:{row['onboard_id']}",
            metadata={"folder": row["folder_name"][:100], "reason": reason[:300]},
        )
        self._say(row, f"Can't make {row['folder_name']} codable: {reason}")

    def _task(self, row, conv_id: int, text: str) -> int:
        """A task only the folder's worker with the `onboard` capability may lease (kind chat,
        so the task table needs no new kind; the lease carries `onboard` instead of a prompt)."""
        tid = self.db.create_task(conv_id, text, row["machine"] if row else MINI, kind="chat")
        with self.db.tx() as c:
            c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (CAPABILITY, tid))
        return tid

    # ---- start: button or /codable -------------------------------------------------------------

    def start(
        self,
        chat_id: int,
        thread_id: int | None,
        binding_id: int | None,
        actor: str,
        test_command: str | None = None,
    ) -> str:
        """Start (or restart) onboarding for the folder topic. Returns the text to show."""
        b = None
        if binding_id is not None:
            b = self.db.one("SELECT * FROM project_binding WHERE binding_id=?", (binding_id,))
        elif thread_id is not None:
            b = self.db.one(
                "SELECT * FROM project_binding WHERE chat_id=? AND message_thread_id=?", (chat_id, thread_id)
            )
        if b is None:
            return "This only works in a project folder's topic (open one with /projects)."
        name = b["name"]
        if b["machine"] != MINI:
            return (
                f"{name} is a MacBook folder. For now only Mac mini folders (HomeData/Projects) can be "
                "made codable; MacBook folders come later."
            )
        root = str(self.c.cfg.projects_root).rstrip("/")
        if not b["path"].startswith(root + "/") or "/" in b["path"][len(root) + 1 :]:
            return f"{name} is not directly under {root}; only those folders can be made codable."
        if test_command is not None:
            test_command = test_command.strip()
            if not _TEST_CMD_OK.fullmatch(test_command):
                return "The test command must be one line of plain text (at most 200 characters)."
        repo = repo_name_for(name)
        if repo is None:
            return f"Can't derive a repo name from '{name}' (it needs letters or digits)."
        existing = self.db.project(repo)
        if existing is not None:
            if (existing["folder_path"] if "folder_path" in existing.keys() else None) == b["path"]:
                return f"{name} is already codable as project {repo}: /dev {repo} <what to change>."
            return f"A project named {repo} already exists, so {name} can't use that name."
        with self.db.tx() as c:
            live = c.execute(
                "SELECT * FROM folder_onboard WHERE machine=? AND path=? AND state IN (%s)"
                % ",".join("?" * len(LIVE_STATES)),
                (b["machine"], b["path"], *LIVE_STATES),
            ).fetchone()
            if live is not None and live["state"] != "ready":
                return f"{name} is already being made codable (step: {live['state']})."
            if live is not None:  # a check waiting for the confirm: start over with a fresh check
                c.execute(
                    "UPDATE folder_onboard SET state='cancelled', reason='restarted', updated_at=?"
                    " WHERE onboard_id=?",
                    (self.db.now(), live["onboard_id"]),
                )
            now = self.db.now()
            cur = c.execute(
                "INSERT INTO folder_onboard (scope, binding_id, machine, folder_name, path, repo, chat_id,"
                " message_thread_id, state, test_command, test_command_source, requested_by, created_at,"
                " updated_at) VALUES (?,?,?,?,?,?,?,?, 'checking', ?,?,?,?,?)",
                (
                    b["scope"],
                    b["binding_id"],
                    b["machine"],
                    name,
                    b["path"],
                    repo,
                    b["chat_id"],
                    b["message_thread_id"],
                    test_command,
                    "owner" if test_command else None,
                    actor,
                    now,
                    now,
                ),
            )
            oid = int(cur.lastrowid)
            branch = f"task/onboard-{oid}"
            conv = self.db.conversation_for(
                b["chat_id"], b["message_thread_id"], b["topic_key"], name[:120], b["machine"]
            )
            tid = self._task(
                None, conv["conversation_id"], f"Check the folder {name} before making it codable."
            )
            c.execute(
                "UPDATE folder_onboard SET branch=?, check_task_id=? WHERE onboard_id=?", (branch, tid, oid)
            )
            self.db.audit(
                actor,
                "folder.onboard",
                "started",
                entity=f"folder_onboard:{oid}",
                metadata={"folder": name[:100], "repo": repo, "task": tid},
            )
        where = "" if self.c.online(b["machine"]) else " (Shelly is offline; it runs when she is back)"
        return (
            f"Checking {name} before making it codable{where}: clean main, history secret scan, "
            "test command. Nothing is changed yet."
        )

    def command(self, chat_id: int, thread_id: int | None, rest: str, message_id: int, actor: str) -> None:
        """`/codable [test command]` in a folder topic."""
        topic = self.c.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = conv["conversation_id"]
        if self.db.inbound_message_exists(cid, message_id):
            return
        self.db.add_message(
            cid, "in", "user", f"/codable {rest}".strip()[:4000], telegram_message_id=message_id
        )
        text = self.start(chat_id, thread_id, None, actor, rest.strip() or None)
        self.c.reply(chat_id, thread_id, pilot_says(text), cid)

    # ---- buttons -------------------------------------------------------------------------------

    def on_callback(self, user_id, chat_id, chat_type, data) -> tuple[str, bool]:
        """(answer text, whether to run the pipeline now). Re-validates user and private chat."""
        actor = f"telegram:{user_id}"
        if user_id != self.c.cfg.authorized_user_id or chat_type != "private" or chat_id != user_id:
            self.db.audit(actor, "folder.onboard.callback", "rejected", metadata={"reason": "user or chat"})
            return "Not allowed.", False
        m = CALLBACK_RE.fullmatch(data or "")
        if m is None:
            return "Unknown button.", False
        act, num = m.group(1), int(m.group(2))
        if act == "mk":
            b = self.db.one("SELECT * FROM project_binding WHERE binding_id=?", (num,))
            if b is None or b["chat_id"] != chat_id:
                return "That folder topic is gone. Send /projects again.", False
            text = self.start(chat_id, b["message_thread_id"], num, actor)
            self.db.enqueue_outbound(
                chat_id, b["message_thread_id"], pilot_says(text), None, None, "coordinator"
            )
            return text[:190], False
        row = self._row(num)
        if row is None or row["chat_id"] != chat_id:
            return "Unknown onboarding.", False
        if row["state"] != "ready":
            return f"Nothing to confirm (step: {row['state']}).", False
        if act == "no":
            self._set(num, state="cancelled", reason="cancelled by Owner", confirmed_by=actor)
            self.db.audit(actor, "folder.onboard", "cancelled", entity=f"folder_onboard:{num}")
            self._say(row, f"Cancelled; {row['folder_name']} is unchanged.")
            return "Cancelled.", False
        self._set(num, state="creating", confirmed_by=actor)
        self.db.audit(
            actor,
            "folder.onboard",
            "confirmed",
            entity=f"folder_onboard:{num}",
            metadata={"repo": row["repo"], "sha": row["main_sha"]},
        )
        self._say(row, f"Creating the harbor repo {row['repo']} for {row['folder_name']}.")
        return "Making it codable.", True

    # ---- worker results ------------------------------------------------------------------------

    def on_complete(self, agent_id: str, info: dict, ok: bool, result: str | None, error: str | None) -> bool:
        """True if the task was an onboarding step (then nothing else is posted for it)."""
        tid = info["task_id"]
        row = self.db.one(
            "SELECT * FROM folder_onboard WHERE check_task_id=? OR publish_task_id=?", (tid, tid)
        )
        if row is None:
            return False
        if row["state"] not in ("checking", "publishing"):
            return True  # cancelled or restarted meanwhile: ignore the late result
        if not ok:
            self._stop(row, error or "the worker reported a failure", agent_id)
            return True
        try:
            payload = (json.loads(result or "{}") or {}).get("onboard") or {}
        except ValueError:
            payload = {}
        sha = payload.get("main_sha")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            self._stop(row, "the worker's report had no main sha", agent_id)
            return True
        if row["state"] == "checking" and row["check_task_id"] == tid:
            self._checked(row, payload, sha)
        elif row["state"] == "publishing" and row["publish_task_id"] == tid:
            if sha != row["main_sha"] or payload.get("pushed_branch") != row["branch"]:
                self._stop(row, "the publish step pushed something other than the confirmed main", agent_id)
                return True
            prev = payload.get("previous_origin")
            summary = json.loads(row["summary"] or "{}")
            summary["previous_origin_kept"] = prev
            summary["origin"] = payload.get("origin")
            self._set(row["onboard_id"], state="seeding", summary=json.dumps(summary, sort_keys=True))
        return True

    def _checked(self, row, payload: dict, sha: str) -> None:
        test_cmd, source = row["test_command"], row["test_command_source"]
        if not test_cmd:
            detected = payload.get("test_command")
            if isinstance(detected, str) and _TEST_CMD_OK.fullmatch(detected):
                test_cmd, source = detected, "detected"
        if not test_cmd:
            self._stop(
                row,
                "no test command found (pyproject with pytest, package.json test script or a "
                "Makefile test target). Reviews need one: send /codable <test command> here.",
            )
            return
        summary = {
            k: payload.get(k)
            for k in ("commits", "files", "blobs_scanned", "not_scanned", "not_scanned_count", "origin")
        }
        self._set(
            row["onboard_id"],
            state="ready",
            main_sha=sha,
            test_command=test_cmd,
            test_command_source=source,
            summary=json.dumps(summary, sort_keys=True),
        )
        origin = payload.get("origin")
        skipped = [str(x) for x in (payload.get("not_scanned") or [])]
        n_skipped = int(payload.get("not_scanned_count") or len(skipped))
        scan = (
            "secret scan of the whole history: clean."
            if not skipped
            else f"secret scan of the history: clean, except {n_skipped} file(s) it could not read "
            f"(binary or over 20 MB, not scanned): {', '.join(skipped[:5])}"
            + (f" and {n_skipped - 5} more" if n_skipped > 5 else "")
            + "."
        )
        lines = [
            f"Make {row['folder_name']} codable?",
            f"- Folder {row['path']} (Mac mini): main at {sha[:12]}, {payload.get('commits')} commits, "
            f"{payload.get('files')} files; {scan}",
            f"- New harbor repo {row['repo']}. Its main starts as this folder's main, imported once "
            "without a review; every later change goes through /dev, review and merge.",
            f"- Tests for reviews: `{test_cmd}` ({'detected' if source == 'detected' else 'yours'}).",
            "- The folder's origin becomes the gateway"
            + (f" (the current origin {origin} is kept as pre-harbor-origin)." if origin else "."),
        ]
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Make codable", "callback_data": f"fo:go:{row['onboard_id']}"},
                    {"text": "Cancel", "callback_data": f"fo:no:{row['onboard_id']}"},
                ]
            ]
        }
        self._say(row, "\n".join(lines), markup)

    # ---- pipeline round: the merge door --------------------------------------------------------

    def advance(self) -> int:
        """Create repos and seed main for confirmed attempts. Never raises (a failure of one
        attempt must not stop the review pipeline)."""
        n = 0
        try:
            self._expire_dead_tasks()
            rows = self.db.query(
                "SELECT * FROM folder_onboard WHERE state IN ('creating', 'seeding') ORDER BY onboard_id"
            )
        except Exception:  # noqa: BLE001
            log.exception("folder onboarding round failed")
            return 0
        for row in rows:
            try:
                n += self._advance_one(row)
            except Exception:  # noqa: BLE001
                log.exception("folder onboarding %s failed", row["onboard_id"])
        return n

    def _expire_dead_tasks(self) -> None:
        """An onboarding task that was stopped (/stop) or failed without a result stops the attempt,
        so the folder is not blocked by a live row forever."""
        rows = self.db.query(
            "SELECT o.*, t.status AS task_status, t.error AS task_error FROM folder_onboard o JOIN task t"
            " ON t.task_id = CASE o.state WHEN 'checking' THEN o.check_task_id ELSE o.publish_task_id END"
            " WHERE o.state IN ('checking', 'publishing') AND t.status IN ('cancelled', 'failed')"
        )
        for r in rows:
            self._stop(r, r["task_error"] or f"its task was {r['task_status']}")

    def _advance_one(self, row) -> int:
        merge = self.c.merge
        if merge is None:
            return 0  # pipeline paused: the attempt waits
        oid = row["onboard_id"]
        if row["state"] == "creating":
            try:
                out = merge.create_repo(row["repo"])
            except MergeUnavailable as e:
                log.warning("create-repo %s: merge door unavailable: %s", row["repo"], e)
                return 0  # retried next round
            except MergeDenied as e:
                self._stop(row, f"harbor refused to create the repo: {e}")
                return 1
            self.db.audit(
                "coordinator",
                "folder.onboard",
                "repo_created",
                entity=f"folder_onboard:{oid}",
                metadata={"repo": row["repo"], "created": bool(out.get("created"))},
            )
            # A repo that already existed AND has a main belongs to something else (two folders
            # whose names map to the same repo, e.g. "My App" and "my_app" -> my-app). Stop
            # before the publishing task exists, so the folder's origin is never pointed at it.
            # An existing repo without main is ours from an interrupted earlier round: go on.
            if not out.get("created") and out.get("main"):
                self._stop(
                    row,
                    f"the harbor repo {row['repo']} already exists with its own main "
                    f"({str(out['main'])[:12]}); it is not this folder's. Rename the folder (or "
                    "remove the old repo) and try again. The folder was not changed.",
                )
                return 1
            with self.db.tx():
                conv = self.db.conversation_for(
                    row["chat_id"], row["message_thread_id"], None, row["folder_name"][:120], row["machine"]
                )
                tid = self._task(
                    row,
                    conv["conversation_id"],
                    f"Push {row['folder_name']} to the harbor repo {row['repo']}.",
                )
                self._set(oid, state="publishing", publish_task_id=tid)
            return 1
        # seeding
        try:
            out = merge.create_repo(row["repo"], row["branch"], row["main_sha"])
        except MergeUnavailable as e:
            log.warning("create-repo seed %s: merge door unavailable: %s", row["repo"], e)
            return 0
        except MergeDenied as e:
            self._stop(row, f"harbor refused to create main from the folder: {e}")
            return 1
        if out.get("main") != row["main_sha"]:
            self._stop(row, "harbor's main is not the folder's main after seeding")
            return 1
        self._register(row)
        return 1

    def _register(self, row) -> None:
        oid, repo = row["onboard_id"], row["repo"]
        with self.db.tx() as c:
            self.db.register_project(
                repo,
                repo,
                "main",
                ["*"],
                row["confirmed_by"] or row["requested_by"],
                row["test_command"],
                row["machine"],
            )
            c.execute("UPDATE project SET folder_path=? WHERE name=?", (row["path"], repo))
            c.execute("UPDATE project_binding SET project=? WHERE binding_id=?", (repo, row["binding_id"]))
            self._set(oid, state="done")
            self.db.audit(
                "coordinator",
                "folder.onboard",
                "done",
                entity=f"folder_onboard:{oid}",
                metadata={"repo": repo, "sha": row["main_sha"], "path": row["path"]},
            )
        summary = json.loads(row["summary"] or "{}")
        kept = summary.get("previous_origin_kept")
        self._say(
            row,
            f"{row['folder_name']} is codable: harbor repo {repo}, main at {row['main_sha'][:12]}, tests "
            f"`{row['test_command']}`. Reviewed changes: /dev {repo} <what to change> (Shelly writes, Inky "
            "reviews). The folder's origin is now the gateway"
            + (f" ({kept} kept as pre-harbor-origin)" if kept else "")
            + "; after a merge, `git pull` in the folder brings it in.",
        )
