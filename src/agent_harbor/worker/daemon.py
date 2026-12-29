"""Worker daemon loop: register, replay the journal, heartbeat, lease, run Claude, report. Runs as
the worker's own unix user from the LaunchAgent com.agentharbor.worker. Synchronous on purpose: one
task at a time.

Every lease, start, PID, checkpoint and outcome is written to the local journal
(~/agent-system/journal.sqlite) BEFORE it is reported. On (re)start, and after any period in which
the coordinator could not be reached, the unreported journal entries are replayed to
/v1/journal/replay before the worker asks for a new lease.
"""

from __future__ import annotations

import logging
import platform
import socket
import threading
import time
from pathlib import Path

import httpx

from agent_harbor import lanes  # task 0130 (WP1): the chat lane
from agent_harbor.awareness import access  # task 0085 (A4b): lease settings for engine steps
from agent_harbor.config import AGENT_LABELS, PROTOCOL_VERSION
from agent_harbor.usage import ledger as usage_ledger  # task 0136 (WP7)
from agent_harbor.worker import engine_email as email_worker  # task 0049 (W15): email path steps
from agent_harbor.worker import engine_web as web_worker  # task 0054 (W20): web job steps
from agent_harbor.worker import (
    folder_check,
    runner_claude,
    runner_dev,
    runner_file_enrich,
    runner_local,
    runner_plan,
    runner_review,
)
from agent_harbor.worker.endpoints import CoordinatorEndpoints
from agent_harbor.worker.journal import Journal
from agent_harbor.worker.local_runtime import LocalRuntime
from agent_harbor.worker.settings import WorkerConfig
from agent_harbor.worker.tailscale_guard import TailscaleGuard

log = logging.getLogger("agent_harbor.worker")


class WorkerDaemon:
    def __init__(
        self,
        cfg: WorkerConfig,
        client: httpx.Client,
        run_task=runner_claude.run_task,
        guard: TailscaleGuard | None = None,
        journal: Journal | None = None,
        run_dev_task=runner_dev.run_dev_task,
        run_review_task=runner_review.run_review_task,
        run_plan_task=runner_plan.run_plan_task,
        run_local_task=runner_local.run_local_task,
        run_onboard_task=folder_check.run_onboard_task,
        local_runtime: LocalRuntime | None = None,
        endpoints: CoordinatorEndpoints | None = None,
        run_file_enrich=runner_file_enrich.run_next,
        fast=None,
    ):
        self.cfg = cfg
        self.fast = fast  # task 0135 (WP6): the chat lane's API fast path (None: CLI only)
        self.run_file_enrich = run_file_enrich  # W9: idle-time file_enrich (mini only)
        self.client = client
        self.run_task = run_task
        self.run_dev_task = run_dev_task
        self.run_review_task = run_review_task
        self.run_plan_task = run_plan_task
        self.run_local_task = run_local_task
        self.run_onboard_task = run_onboard_task
        if local_runtime is None and cfg.local.enabled:
            local_runtime = LocalRuntime(cfg.local)
        self.local = local_runtime  # None: this worker never runs local models
        self.guard = guard  # checked before EVERY request (the token travels in each one)
        # WP4: LAN first, Tailscale fallback. When set, it owns the path choice and the Tailscale
        # guard (only checked when the Tailscale path is used); `guard` above is then unused.
        self.endpoints = endpoints
        self._last_projects_report = float("-inf")
        self.journal = journal if journal is not None else Journal(cfg.journal_path)
        self.agent_id: str | None = None
        self._last_heartbeat = 0.0
        self._personal_sent: list | None = None  # task 0074: last personal-tools listing sent
        self.replay_needed = True  # on start: replay before the first lease
        self._long_polled = False  # task 0130: the last lease call waited on the coordinator
        self._hold_reason: str | None = None

    def _post(self, path: str, json: dict | None = None, timeout: float | None = None) -> httpx.Response:
        kw = {"timeout": timeout} if timeout is not None else {}  # task 0130: the long-poll's own limit
        if self.endpoints is not None:
            base = self.endpoints.base_url()  # raises CoordinatorPathUntrusted: offline
            try:
                return self.client.post(base + path, json=json or {}, **kw)
            except httpx.TransportError:
                self.endpoints.failed()  # next request selects again, LAN first
                raise
        if self.guard is not None:
            self.guard.require()  # raises CoordinatorPathUntrusted (an httpx.ConnectError): offline
        return self.client.post(path, json=json or {}, **kw)

    def _version_or_none(self) -> str | None:
        try:
            return runner_claude.installed_version(self.cfg.claude_bin)
        except runner_claude.VersionMismatch:
            return None

    def register(self) -> str:
        r = self._post(
            "/v1/register",
            {
                "protocol_version": PROTOCOL_VERSION,
                "hostname": socket.gethostname(),
                "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
                "claude_version": self._version_or_none(),
                "capabilities": self.capabilities(),
            },
        )
        r.raise_for_status()
        self.agent_id = r.json()["agent_id"]
        self._last_heartbeat = time.monotonic()
        log.info("registered as %s", self.agent_id)
        return self.agent_id

    def capabilities(self) -> dict:
        # plan: All Agents planning step; context: Phase 4 context builder + provenance reports
        caps = {"chat": True, "journal": True, "plan": True, "context": True}
        if self.cfg.lane:  # task 0130: a lane runs only chat turns (and planning steps)
            caps["lane"] = self.cfg.lane
            own = self.personal_tools_summary()
            if own is not None:
                caps["personal_tools"] = own
                self._personal_sent = own
            return caps
        if self.cfg.dev_enabled:
            caps["dev"] = True
        if self.cfg.review_enabled:
            caps["review"] = True
        if folder_check.onboard_capable(self.cfg):  # task 0039: HomeData project folders
            caps["onboard"] = True
        if email_worker.capable():  # task 0049 (W15): the setup session enabled the mail allowlist
            caps[email_worker.ENGINE_CAPABILITY] = True
        if web_worker.capable():  # task 0054 (W20): web watchers and page runs (mini only)
            caps[web_worker.ENGINE_WEB] = True
        if self.cfg.harbor_sudo_open is not None:  # checked at start (coding_gate): "open" forces coding off
            # "accepted" (task 0034): open, but coding kept on by the owner's accept switch
            sudo_open = "accepted" if self.cfg.harbor_sudo_accepted else "open"
            caps["harbor_sudo"] = sudo_open if self.cfg.harbor_sudo_open else "closed"
        if self.local is not None:
            # the router only picks a model this worker reports as present (the guards run again
            # before each load); empty list = local enabled but nothing usable
            caps["local"] = True
            caps["local_models"] = self.local.available_models()
            caps["local_backend"] = self.cfg.local.backend
        own = self.personal_tools_summary()
        if own is not None:  # task 0074: listed by /status full (name, agent, enabled)
            caps["personal_tools"] = own
            self._personal_sent = own
        return caps

    def personal_tools_summary(self) -> list | None:
        """The agent's own tools (worker/personal_tools.summary); None without an agent name or on
        any error (a listing problem must never stop a register or heartbeat)."""
        if not self.cfg.agent_name:
            return None
        try:
            from agent_harbor.worker import personal_tools

            return personal_tools.summary(self.cfg.personal_tools_root, self.cfg.agent_name)
        except Exception as e:  # noqa: BLE001
            log.warning("personal tools listing failed: %s", e)
            return None

    def replay(self) -> list[dict]:
        """Send every unreported journal entry; record the coordinator's verdict for each."""
        entries = self.journal.replay_entries()
        r = self._post("/v1/journal/replay", {"entries": entries})
        r.raise_for_status()
        results = r.json().get("results", [])
        for res in results:
            self.journal.mark_reported(int(res["execution_id"]), str(res["result"]))
            log.info("journal replay: execution %s -> %s", res["execution_id"], res["result"])
        self.replay_needed = False
        return results

    def project_listing(self) -> dict | None:
        """WP4 /projects: this machine's project folders (names only) for the coordinator. Roots on
        external volumes are skipped: the coordinator lists HomeData itself, with its guards."""
        from agent_harbor.project_topics import list_project_dirs

        home = str(Path.home())
        protected = tuple(f"{home}/{d}" for d in ("Documents", "Desktop", "Downloads", "Library"))
        for root in self.cfg.projects_roots:
            if root.startswith("/Volumes/"):
                continue
            # task 0064: privacy-protected folders (the mini's ~/Documents/Projects) are listed by the
            # coordinator with a timeout; a heartbeat must never touch them
            if any(root == p or root.startswith(p + "/") for p in protected):
                continue
            try:
                return {"root": root, "names": list_project_dirs(Path(root))}
            except OSError:
                continue
        return None

    def heartbeat_if_due(self) -> None:
        if time.monotonic() - self._last_heartbeat >= self.cfg.heartbeat_interval_s:
            body: dict = {"claude_version": self._version_or_none()}
            report_due = time.monotonic() - self._last_projects_report >= self.cfg.projects_report_interval_s
            listing = self.project_listing() if report_due else None
            if listing is not None:
                body["projects"] = listing
            own = self.personal_tools_summary()
            if own is not None and own != self._personal_sent:
                body["personal_tools"] = own  # task 0074: only when it changed
            self._post("/v1/heartbeat", body).raise_for_status()
            self._last_heartbeat = time.monotonic()
            if "personal_tools" in body:
                self._personal_sent = body["personal_tools"]
            if report_due:
                self._last_projects_report = self._last_heartbeat

    def lane_memory_ok(self) -> tuple[bool, str]:
        """Task 0130 (design 3.2, slot B): before the chat lane may start Claude, memory pressure
        must be normal with at least `lane_min_free_gib` available. A failed read counts as ok
        (the batch worker would start the same Claude anyway; the lane must not stall on sysctl)."""
        try:
            from agent_harbor.worker.local_runtime import GIB, read_memory

            mem = read_memory()
        except Exception as e:  # noqa: BLE001
            log.warning("memory read failed (%s); the lane goes on", type(e).__name__)
            return True, "unknown"
        if mem.pressure_level != 1:
            return False, f"memory pressure level {mem.pressure_level}"
        if mem.available_bytes < self.cfg.lane_min_free_gib * GIB:
            return (
                False,
                f"available {mem.available_bytes / GIB:.1f} GiB < {self.cfg.lane_min_free_gib:g} GiB",
            )
        return True, "ok"

    def _lease_request(self) -> httpx.Response:
        """The lease call: a plain poll for a batch worker; for a lane a long-poll (`wait`, with an
        HTTP timeout 10 s past it), or a hold report when memory is short."""
        self._long_polled = False
        if not self.cfg.lane:
            return self._post("/v1/lease/next")
        ok, why = self.lane_memory_ok()
        if not ok:
            if self._hold_reason != why:
                log.warning("chat lane holding back: %s (the batch worker serves chat meanwhile)", why)
            self._hold_reason = why
            return self._post("/v1/lease/next?hold=memory")
        if self._hold_reason:
            log.info("chat lane taking work again (%s was the hold)", self._hold_reason)
            self._hold_reason = None
        self._long_polled = True
        wait = self.cfg.lease_wait_s
        return self._post(f"/v1/lease/next?wait={wait:g}", timeout=wait + 10.0)

    def run_once(self) -> dict | None:
        """Lease and run at most one task. Returns the completion response (or None if idle)."""
        if self.replay_needed:
            self.replay()
        r = self._lease_request()
        r.raise_for_status()
        data = r.json()
        if data.get("replay_required"):
            self.replay_needed = True
            return None
        task = data.get("task")
        if not task:
            return None
        eid, fence = task["execution_id"], task["fencing_token"]
        self.journal.record_lease(task)
        log.info("leased task %s (execution %s, fence %s)", task["task_id"], eid, fence)
        lease_lost = threading.Event()
        state = {"pid": None}

        def tick() -> bool:
            """Report progress (extends the lease). False once the lease is lost: stop Claude."""
            if lease_lost.is_set():
                return False
            try:
                resp = self._post(
                    f"/v1/executions/{eid}/progress",
                    {"fencing_token": fence, "note": "running", "pid": state["pid"]},
                )
            except httpx.HTTPError as e:
                log.warning("progress report failed: %s", e)
                return True  # transient; the lease is still ours until the coordinator says otherwise
            if resp.status_code == 409:
                lease_lost.set()
                log.warning("lease for execution %s lost: %s", eid, resp.text[:200])
                return False
            if resp.status_code == 200:
                self._last_heartbeat = time.monotonic()
                started.set()
            return True

        def on_pid(pid: int) -> None:
            state["pid"] = pid
            self.journal.set_pid(eid, pid)

        tick.on_pid = on_pid  # type: ignore[attr-defined]
        tick.checkpoint = lambda name, detail=None: self.journal.checkpoint(eid, name, detail)  # type: ignore[attr-defined]

        started = threading.Event()
        tick()  # marks the execution running and extends the lease before the model starts
        if lease_lost.is_set() or not started.is_set():
            log.warning("execution %s not started: lease not confirmed by the coordinator", eid)
            if lease_lost.is_set():
                self.journal.mark_reported(eid, "lease_lost")
            else:  # stays 'leased' in the journal: replay tells the coordinator it never started
                self.replay_needed = True
            return {"ok": False, "lease_lost": lease_lost.is_set(), "started": False}
        self.journal.mark_running(eid)
        log.info("execution %s started (task %s, %s)", eid, task["task_id"], task.get("kind", "chat"))
        me = lanes.host_of(self.agent_id) or ""  # task 0130: the chat lane is its host (Shelly)
        label = AGENT_LABELS.get(me, "worker agent")
        ident = task.get("agent") if isinstance(task.get("agent"), dict) else {}
        if ident.get("agent_id") == me and ident.get("name") and ident.get("machine"):
            # task 0081: the coordinator's effective name (a rename by setting, no worker restart)
            label = f"{str(ident['machine'])[:40]} agent {str(ident['name'])[:24]}"
        sink = self._stream_sink(task, eid, fence, lease_lost)  # task 0134 (WP5): tick.stream
        if sink is not None:
            tick.stream = sink  # type: ignore[attr-defined]
        try:
            res = self._dispatch(task, label, tick)
        finally:
            if sink is not None:
                sink.close()
        extra = self._ask_fields(task, res)  # task 0033: question + risky matches; files removed
        took = (extra.get("ask") or {}).get("kind") == "takeover"  # task 0107: parked on a takeover
        lost = lease_lost.is_set() or bool(getattr(res, "lease_lost", False))
        self._handoff(task, eid, fence, res, parked=bool(extra.get("ask")), lost=lost)  # task 0142
        _browser_reap(finished_task=task.get("task_id"), parked=took)
        return self._report(task, eid, fence, res, extra, lease_lost)

    def _stream_sink(self, task: dict, eid: int, fence: int, lease_lost: threading.Event):
        """Task 0134 (WP5): a StreamPoster for a lease marked `stream` (a chat turn he waits for,
        switch stream_replies on). A 409 on a stream post (Stop, or the lease gone) sets lease_lost,
        so the run stops and nothing is reported. None otherwise."""
        if not task.get("stream"):
            return None
        from agent_harbor.worker import stream

        return stream.StreamPoster(
            lambda path, body: self._post(path, body, timeout=5.0),
            eid,
            fence,
            lang=stream.guess_lang(task.get("prompt")),
            on_stopped=lease_lost.set,
        )

    def _dispatch(self, task: dict, label: str, tick):
        """Run the leased task with the runner its kind needs. Returns the runner's RunResult."""
        # task 0039: folder onboarding step (no model). A task that requires `onboard` but carries
        # no onboarding data goes here too and is refused, never run as a chat in the folder.
        if task.get("onboard") or task.get("required_capability") == "onboard":
            res = self.run_onboard_task(self.cfg, task, label, tick)
        elif isinstance(task.get("engine"), dict) and task["engine"].get("mode") == "list_routing":
            # task 0089 (A2c): one routed reminder (harbor-mac rem create/complete); never a chat
            from agent_harbor.worker.engine_list_routing import run_list_routing

            with access.use(task):  # task 0094: his reminder-write setting from the verified lease
                res = run_list_routing(self.cfg, task, label, tick)
        elif task.get("required_capability") == web_worker.ENGINE_WEB:
            # task 0054 (W20): web job step (fetch, diff, PDFs, triage, executor); never a chat
            with access.use(task):  # task 0085 (A4b): the executor reads his settings from the lease
                res = web_worker.run_web_task(self.cfg, task, label, tick)
        elif task.get("required_capability") == email_worker.ENGINE_CAPABILITY or (
            isinstance(task.get("engine"), dict) and "mode" in task["engine"]
        ):  # task 0050: W14's chat leases also carry `engine` (the ticket), never routed here
            # task 0049 (W15): email path step (probe, triage, executor); never run as a chat
            with access.use(task):  # task 0085 (A4b): the executor reads his settings from the lease
                res = email_worker.run_engine_task(self.cfg, task, label, tick)
        elif task.get("kind") == "dev":
            res = self.run_dev_task(self.cfg, task, label, tick)
        elif task.get("kind") == "review":
            res = self.run_review_task(self.cfg, task, label, tick)
        elif task.get("kind") == "plan":
            res = self.run_plan_task(self.cfg, task, label, tick)
        elif task.get("kind") == "local":
            res = self.run_local_task(self.cfg, task, label, tick, self.local)
        else:
            res = self.run_chat(task, label, tick)  # task 0135: fast path first in the chat lane
        return res

    def _report(self, task: dict, eid: int, fence: int, res, extra: dict, lease_lost: threading.Event):
        """Journal the outcome, then /complete (unchanged from before task 0134's split)."""
        if lease_lost.is_set() or res.lease_lost:
            log.warning("execution %s stopped: lease lost; nothing reported", eid)
            self.journal.mark_reported(eid, "lease_lost")
            return {"ok": False, "lease_lost": True}
        body = {
            "fencing_token": fence,
            "status": "completed" if res.ok else "failed",
            "result": res.result,
            "error": res.error,
            "session_id": res.session_id,
            "cost_usd": res.cost_usd,
            "num_turns": res.num_turns,
            "duration_ms": res.duration_ms,
            "claude_version": res.claude_version,
            "model": res.model or self.cfg.model,
            "branch": res.branch,
            "base_sha": res.base_sha,
            "commit_sha": res.commit_sha,
        }
        if res.review is not None:
            body["review"] = res.review
        if res.context is not None:
            body["context"] = res.context
        if res.summary is not None:
            body["summary"] = res.summary
        if res.context_tokens is not None:
            body["context_tokens"] = res.context_tokens
        if res.children:
            body["children"] = res.children
        if res.local is not None:
            body["local"] = res.local
        if getattr(res, "failure", None) and not res.ok:  # task 0100 (F1): the failure record's facts
            body["failure"] = res.failure
        if (usage := usage_ledger.usage_report(getattr(res, "raw", None))) is not None:
            body["usage"] = usage  # task 0136 (WP7): tokens for the usage ledger
        body.update(extra)
        self.journal.record_outcome(eid, body)  # on disk before the coordinator hears of it
        try:
            resp = self._post(f"/v1/executions/{eid}/complete", body)
        except httpx.HTTPError:
            self.replay_needed = True  # the outcome waits in the journal
            raise
        if resp.status_code == 409:
            log.warning("completion of execution %s not accepted: %s", eid, resp.text[:200])
            detail = resp.text
            self.journal.mark_reported(eid, "duplicate" if "duplicate" in detail else "superseded")
            return {"ok": False, "superseded": "duplicate" not in detail, "duplicate": "duplicate" in detail}
        if resp.status_code >= 500:
            self.replay_needed = True
        resp.raise_for_status()
        self.journal.mark_reported(eid, body["status"])
        log.info(
            "task %s %s (cost %s, turns %s)", task["task_id"], body["status"], res.cost_usd, res.num_turns
        )
        return resp.json()

    # ---- task 0135 (WP6): the API fast path --------------------------------------------------------

    def run_chat(self, task: dict, label: str, tick):
        """A chat turn. In the chat lane with a fast path: the router (rules, no model) picks the
        direct API or the CLI path; when the fast path stops (handoff, a cap, two API errors, a
        refusal, the ledger down) the SAME lease continues on the CLI path with a short note.
        Everywhere else: the CLI path exactly as before."""
        import dataclasses

        from agent_harbor import chat_model

        # task 0141 (/model): his choice for the CLI path's --model (auto keeps the worker's model)
        cli_cfg = self.cfg
        want = chat_model.cli_model(task.get("chat_model"), self.cfg.model)
        if want != self.cfg.model and not task.get("engine"):
            cli_cfg = dataclasses.replace(self.cfg, model=want)
        if self.fast is None or not self.cfg.lane:
            return self.run_task(cli_cfg, task, label, tick)
        from agent_harbor.awareness import switches
        from agent_harbor.worker import fast_path, router

        r = router.route(task, switch_on=switches.enabled("fast_path"), key_present=True)
        if r.path != router.FAST:
            log.info("task %s: CLI path (%s)", task.get("task_id"), r.reason)
            return self.run_task(cli_cfg, task, label, tick)
        role = chat_model.fast_role(task.get("chat_model"), r.role)
        try:
            fr = self.fast.run(self.cfg, task, label, role, tick, self._fast_sink(tick))
        except Exception:  # noqa: BLE001 - the CLI path still answers the turn
            log.exception("fast path failed for task %s", task.get("task_id"))
            fr = fast_path.FastResult(handled=False, reason="fast path error")
        if fr.handled:
            log.info(
                "task %s answered on the fast path (%s, %d calls, %d ms)",
                task.get("task_id"), fr.model, len(fr.calls), fr.duration_ms,
            )
            # cost_usd stays None: real money is in the ledger rows already (no notional double count)
            return runner_claude.RunResult(
                True, fr.text, None, None, None, len(fr.calls), fr.duration_ms, None, model=fr.model
            )
        if fr.reason == "lease lost":
            return runner_claude.RunResult(
                False, None, "lease lost", None, None, None, None, None, lease_lost=True
            )
        return self.run_task(cli_cfg, dict(task, prompt=fast_path.handoff_prompt(task, fr)), label, tick)

    @staticmethod
    def _fast_sink(tick):
        """WP5's sink attached to this run's tick (`stream.sink_of(tick)`, task/0134), else a no-op
        sink (no WP5, or streaming off: the reply arrives in one message)."""
        from agent_harbor.worker.fast_path import NullSink

        try:
            from agent_harbor.worker import stream  # type: ignore[attr-defined]

            return stream.sink_of(tick)
        except Exception:  # noqa: BLE001
            return NullSink()

    def record_llm_calls(self, task: dict, rows: list[dict]) -> bool:
        """Report fast-path API calls to the coordinator's ledger (WP7). False = not recorded."""
        try:
            r = self._post(
                f"/v1/executions/{task['execution_id']}/llm_calls",
                {"fencing_token": task["fencing_token"], "calls": rows},
            )
        except httpx.HTTPError as e:
            log.warning("ledger report failed: %s", type(e).__name__)
            return False
        if r.status_code != 200:
            log.warning("ledger report refused: %s", r.status_code)
            return False
        return True

    def _handoff(self, task: dict, eid: int, fence: int, res, parked: bool, lost: bool = False) -> None:
        """Task 0142: the turn ran `harbor-handoff`. While the lease is still ours, ask the coordinator
        for one chat task for the other agent in the same chat (it answers there itself). The file
        is always removed. A lost lease, a parked or failed turn hands nothing over; a refused or
        unreachable spawn (one retry: the spawn is idempotent per parent) adds a plain note to the
        reply so he is never left waiting. Never raises."""
        from agent_harbor.worker import handoff

        try:
            h = handoff.collect(self.cfg, task)
        except Exception:  # noqa: BLE001
            log.exception("hand-over file of execution %s not read", eid)
            return
        if h is None or lost:
            return
        who = handoff.LABELS.get(h["to"], h["to"])
        if parked or not res.ok:
            log.warning("hand-over of task %s dropped (parked=%s ok=%s)", task.get("task_id"), parked, res.ok)
            return
        child = handoff.child_for(task, h, lanes.host_of(self.agent_id))
        if child is None:
            return
        body = {"execution_id": eid, "fencing_token": fence, "children": [child], "aggregate": False}
        status, detail = None, ""
        for _ in range(2):
            try:
                resp = self._post(f"/v1/tasks/{int(task['task_id'])}/children", body)
                status, detail = resp.status_code, resp.text[:200]
                break
            except Exception as e:  # noqa: BLE001 - transport error: one retry, then the note
                detail = str(e)[:200]
        if status == 200:
            log.info("task %s handed over to %s", task["task_id"], h["to"])
            return
        log.warning("hand-over of task %s not done: %s %s", task["task_id"], status, detail)
        note = f"(I could not pass this to {who} just now; say it again and I will retry.)"
        res.result = f"{res.result or ''}\n\n{note}".strip()

    def _ask_fields(self, task: dict, res) -> dict:
        """`ask` (the session asked the owner: the coordinator parks the task) and `risky` (matches
        of the risky-actions hook) for the completion body (worker/ask_park.py). Never raises."""
        from agent_harbor.worker import ask_park
        from agent_harbor.worker import session as claude_session

        try:
            return ask_park.collect(
                self.cfg, task, res, claude_session.agent_names(self.cfg, task), claude_session.scope_of(task)
            )
        except Exception:  # noqa: BLE001 - a broken ask/risky file must not lose the outcome
            log.exception("ask/risky files of execution %s not read", task.get("execution_id"))
            return {}

    def file_enrich_once(self) -> bool:
        """W9: when no coordinator task is waiting, run ONE file_enrich request from harbor-files'
        local spool (worker/runner_file_enrich.py). Heartbeats continue during the run. Never raises."""

        def tick() -> bool:
            try:
                self.heartbeat_if_due()
            except httpx.HTTPError:
                pass
            return True

        try:
            return self.run_file_enrich(self.cfg, tick) is not None
        except Exception:  # noqa: BLE001 - a broken request must not stop the worker
            log.exception("file_enrich run failed")
            return False

    def run_forever(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        if not self.cfg.lane:  # task 0130: a lane's start must not close the batch worker's browser
            _browser_reap(at_start=True)  # task 0107: no Chromium survives a worker restart
        backoff = 1.0
        while not stop.is_set():
            try:
                if self.agent_id is None:
                    self.register()
                self.heartbeat_if_due()
                if self.local is not None:
                    self.local.reap_idle()  # mlx_lm.server stops after its idle time
                did = self.run_once()
                backoff = 1.0
                if self.cfg.lane:
                    # task 0130: the long-poll already waited on the coordinator; a hold or a
                    # replay answer sleeps the poll interval. No file_enrich in the lane.
                    if did is None and not self._long_polled:
                        stop.wait(self.cfg.poll_interval_s)
                elif did is None and not self.file_enrich_once():  # W9: idle -> one file_enrich
                    stop.wait(self.cfg.poll_interval_s)
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 401:
                    log.error("coordinator rejected this worker's token (401); check the Keychain item")
                elif e.response.status_code == 409:
                    self.agent_id = None  # re-register
                self.replay_needed = True
                log.warning("coordinator error %s; retrying in %.0fs", e.response.status_code, backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, 60)
            except httpx.HTTPError as e:
                self.replay_needed = True  # reconnecting: the journal goes first
                log.warning("coordinator unreachable (%s); retrying in %.0fs", type(e).__name__, backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, 60)
        if self.local is not None:
            self.local.stop()


def _browser_reap(**kw) -> None:
    """Task 0107 (browser design 4.3): the browser reaper at worker start and after every
    execution (a host whose task ended and is not parked on a takeover closes). A no-op without a
    browser run dir (the MacBook); never raises."""
    try:
        from agent_harbor.browser import reaper

        reaper.reap(**kw)
    except Exception:  # noqa: BLE001 - the browser never breaks the worker
        log.exception("browser reaper failed")


def main() -> int:
    import signal

    from agent_harbor import personal
    from agent_harbor.redact import DEFAULT_FORMAT, RedactingFormatter
    from agent_harbor.worker import coding_gate
    from agent_harbor.worker.keychain import read_token

    personal.require_ready()  # never run with example addresses
    cfg = WorkerConfig.from_env()
    if cfg.lane:  # task 0130: the chat lane's own token, Keychain then secrets.env
        from agent_harbor.worker.keychain import read_lane_token

        token = read_lane_token(cfg.keychain_service, cfg.secrets_env_path)
    else:
        token = read_token(cfg.keychain_service)
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter([token], DEFAULT_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = coding_gate.apply(cfg)  # no dev/review while `sudo -n -u harbor` works (night rule)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    guard = TailscaleGuard.for_url(cfg.coordinator_url)  # None for the mini's loopback URL
    endpoints = None
    if guard is not None and cfg.coordinator_lan_url:
        # WP4: the MacBook tries the mini's LAN address first, Tailscale (guarded) as fallback
        endpoints = CoordinatorEndpoints(
            cfg.coordinator_url,
            cfg.coordinator_lan_url,
            token,
            cfg.lan_subnets,
            guard=guard,
            probe_timeout_s=cfg.lan_probe_timeout_s,
            retry_s=cfg.lan_retry_s,
        )
    fast = None
    if cfg.lane == "chat":  # task 0135 (WP6): the API key, read here only, never in any child env
        fast = _fast_path(cfg, handler)
    if cfg.lane:
        log.info("chat lane worker (lane %s, long-poll %gs)", cfg.lane, cfg.lease_wait_s)
    with httpx.Client(
        base_url=cfg.coordinator_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(30.0),
        follow_redirects=False,
    ) as client:
        daemon = WorkerDaemon(cfg, client, guard=guard, endpoints=endpoints)
        if fast is not None:
            fast.record = daemon.record_llm_calls
            daemon.fast = fast
        daemon.run_forever(stop)
    return 0


def _fast_path(cfg, handler):
    """Task 0135: the chat lane's FastPath, or None (no key, no SDK). The key goes into the log
    redactor before anything can log it."""
    from agent_harbor.redact import DEFAULT_FORMAT, RedactingFormatter
    from agent_harbor.worker import fast_path

    key = fast_path.read_api_key(cfg.secrets_env_path)
    if key is None:
        log.info("fast path off: no API key")
        return None
    secrets = list(getattr(handler.formatter, "secrets", []) or [])
    handler.setFormatter(RedactingFormatter([*secrets, key.reveal()], DEFAULT_FORMAT))
    try:
        client = fast_path.make_client(key)
    except Exception as e:  # noqa: BLE001 - the `chat` extra is missing: CLI path only
        log.warning("fast path off: Anthropic SDK not usable (%s)", type(e).__name__)
        return None
    log.info("fast path ready (key present)")
    return fast_path.FastPath(client, record=lambda task, rows: False)
