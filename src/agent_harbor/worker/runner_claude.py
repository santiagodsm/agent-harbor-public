"""Run one Claude Code invocation for a leased task.

    claude -p <prompt> --output-format json --model opus   (no turn or dollar limit: task 0143b)
           --append-system-prompt <brief> [--add-dir <approved project dir>]... [--resume <id>]
           + what worker/session.py adds to EVERY claude process: --dangerously-skip-permissions,
             the audit hook (--settings), the catalog's MCP servers (--strict-mcp-config
             --mcp-config) and skills (--add-dir <session dir>), DISABLE_AUTOUPDATER=1

from a stable per-conversation directory (~/agent-workspaces/conversations/<conversation_id>),
because Claude Code stores sessions per working directory. The run is wrapped by
`caffeinate -i -w <pid>` so the machine does not idle-sleep mid-task. The installed version must
equal the pinned one, otherwise nothing is sent to Claude.

Since the night of 2026-10-26 there is no sandbox: Claude runs with full read/write/command
access as the worker's unix user (never root, no passwordless sudo). Who may give it work is
decided by the coordinator (Telegram user-ID lock); what it did is in the audit log.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.awareness.models import check_lease_model  # task 0077
from agent_harbor.claude_result import session_error
from agent_harbor.worker import attachments  # task 0137 (WP8)
from agent_harbor.worker.settings import WorkerConfig


class VersionMismatch(RuntimeError):
    pass


LEASE_LOST = -2  # _invoke return code when the coordinator revoked the lease mid-run
Tick = Callable[[], "bool | None"]  # False = lease lost, stop now


@dataclass
class RunResult:
    ok: bool
    result: str | None
    error: str | None
    session_id: str | None
    cost_usd: float | None
    num_turns: int | None
    duration_ms: int | None
    claude_version: str | None
    raw: dict | None = None
    lease_lost: bool = False
    branch: str | None = None  # dev tasks: what was pushed through the gateway
    base_sha: str | None = None
    commit_sha: str | None = None
    review: dict | None = None  # review tasks: verdict, tests, findings, review branch
    context: dict | None = None  # Phase 4: provenance + project documents the context builder used
    summary: dict | None = None  # rollover: {from_session_id, text} when a fresh session was started
    context_tokens: int | None = None  # input context of the run (JSON usage), for rollover thresholds
    children: list | None = None  # plan tasks: the child tasks to create
    local: dict | None = None  # local tasks: route, class, model, backend, guard, validation
    model: str | None = None  # the model that actually ran (default: the worker's Claude model)
    failure: dict | None = None  # task 0100 (F1): facts for the coordinator's failure record


def context_tokens(data: dict | None) -> int | None:
    """The run's context size from Claude Code's JSON `usage` (input incl. cache + output)."""
    u = (data or {}).get("usage")
    if not isinstance(u, dict):
        return None
    total = 0
    for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
        v = u.get(k)
        if isinstance(v, int) and v >= 0:
            total += v
    return total


def installed_version(claude_bin: str) -> str:
    try:
        proc = subprocess.run(
            [claude_bin, "--version"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise VersionMismatch(f"cannot run {claude_bin} --version: {e}") from e
    words = proc.stdout.strip().split()
    if proc.returncode != 0 or not words:
        raise VersionMismatch(f"{claude_bin} --version failed (exit {proc.returncode})")
    return words[0]


def check_version(cfg: WorkerConfig) -> str:
    v = installed_version(cfg.claude_bin)
    if v != cfg.pinned_version:
        raise VersionMismatch(f"claude --version reports {v}; pinned {cfg.pinned_version}. Refusing to run.")
    return v


# Task 0018: replies are converted from markdown to Telegram HTML; keep them in what converts well.
TELEGRAM_FORMAT_HINT = (
    "Keep formatting simple: just bold, short lists and code; no tables or nested lists."
)


PROFILE_MAX_CHARS = 4000  # the coordinator caps it at 3500; this is the worker's own backstop
AWARENESS_MAX_CHARS = 8000  # task 0079: worker backstop for the awareness brief (design 4.4)


def system_brief(task: dict, agent_label: str) -> str:
    brief = _base_brief(task, agent_label)
    # task 0070: the person's approved profile (how he writes, what he prefers), chat/act only
    prof = task.get("profile")
    if isinstance(prof, str) and prof.strip() and task.get("kind", "chat") == "chat":
        brief += "\n\n" + prof.strip()[:PROFILE_MAX_CHARS]
    # task 0079 (A2): the awareness brief, after the profile (the coordinator caps it at 6,200)
    aw = task.get("awareness")
    if isinstance(aw, str) and aw.strip() and task.get("kind", "chat") == "chat":
        brief += "\n\n" + aw.strip()[:AWARENESS_MAX_CHARS]
    # task 0100 (F1, item 1.6): open failures in this conversation, so the agent can explain them
    of = task.get("open_failures")
    if isinstance(of, str) and of.strip() and task.get("kind", "chat") == "chat":
        brief += "\n\n" + of.strip()[:OPEN_FAILURES_MAX_CHARS]
    return brief


# task 0100 (F1, handoff item 1.2 same-error rule): inside a run, never repeat a failing call
SAME_ERROR_RULE = (
    "If the same tool call fails twice with the same error, stop calling it and change approach "
    "(another tool, another input, or say what is missing)."
)
OPEN_FAILURES_MAX_CHARS = 1200  # task 0100 (F1): the coordinator sends at most 3 short lines


def _base_brief(task: dict, agent_label: str) -> str:
    return (
        f"You are the {agent_label} in Owner's Agent Harbor. This is the conversation "
        f"'{task['conversation_title']}' (id {task['conversation_id']}); it is separate from every other "
        "conversation. You can read files, run commands and use the tools listed below. Actions "
        "on the risky list (sending anything to someone else, spending money, deleting what you "
        "did not create, changing other people's events, sharing) need Owner's approval "
        "through ask_owner first. "
        "Answer concisely; your reply is sent to Telegram. " + TELEGRAM_FORMAT_HINT + " " + SAME_ERROR_RULE
    )


def approved_add_dirs(cfg: WorkerConfig, requested) -> list[str]:
    """Directories passed with --add-dir: only those the owner approved in the worker config
    (HARBOR_APPROVED_PROJECT_DIRS), compared after resolving symlinks, and only if they exist.
    Anything a task (i.e. the model or a message) asks for beyond that is dropped."""
    approved = {Path(p).resolve() for p in cfg.approved_project_dirs}
    out: list[str] = []
    for p in requested or ():
        try:
            rp = Path(str(p)).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if rp in approved and rp.is_dir() and str(rp) not in out:
            out.append(str(rp))
    return out


def build_command(
    cfg: WorkerConfig,
    prompt: str,
    session_id: str | None,
    brief: str,
    add_dirs: list[str] | None = None,
    stream: bool = False,
    *,
    system_prompt: str | None = None,
) -> list[str]:
    """`system_prompt` (task 0131, chat prompt v2): replace Claude Code's system prompt with it
    (`--system-prompt`, snapshot off, see worker/chat_prompt.py) instead of appending `brief`; the
    prompt is then NOT on the command line: the caller sends it on stdin."""
    if system_prompt is not None:
        from agent_harbor.worker import chat_prompt

        cmd = [
            cfg.claude_bin,
            "-p",
            "--output-format",
            # task 0138: WP5's stream-json flags apply to the v2 chat prompt too
            *(["stream-json", "--verbose", "--include-partial-messages"] if stream else ["json"]),
            "--model",
            check_lease_model(cfg.model, "chat"),
            chat_prompt.SYSTEM_FLAG,
            system_prompt,
            *chat_prompt.SNAPSHOT_ARGS,
        ]
        return _tail_flags(cfg, cmd, session_id, add_dirs)
    # The prompt goes right after -p: variadic flags such as --allowedTools would swallow a
    # trailing positional argument. A leading '-' would be parsed as an option, so pad it.
    safe_prompt = " " + prompt if prompt.startswith("-") else prompt
    cmd = [
        cfg.claude_bin,
        "-p",
        safe_prompt,
        "--output-format",
        # task 0134 (WP5): stream-json (+ partial messages, which need --verbose) for a streamed chat
        # turn; the last line is still the same `result` object _parse_output reads
        *(["stream-json", "--verbose", "--include-partial-messages"] if stream else ["json"]),
        "--model",
        check_lease_model(cfg.model, "chat"),  # task 0077: the model policy, last check before Claude
        "--append-system-prompt",
        brief,
    ]
    return _tail_flags(cfg, cmd, session_id, add_dirs)


def _tail_flags(
    cfg: WorkerConfig, cmd: list[str], session_id: str | None, add_dirs: list[str] | None
) -> list[str]:
    for d in add_dirs or ():
        cmd += ["--add-dir", d]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def conversation_dir(cfg: WorkerConfig, conversation_id: int, reset: int | None = 0) -> Path:
    """The worker's folder for a topic's conversation. After /new (task 0021) the lease carries
    `conversation_reset` (the /new message id) and the folder is <id>-new<reset>, so files and
    Claude's per-folder auto-memory from before /new do not carry over. 0/None: the original
    <id> folder (unchanged for topics that never used /new)."""
    name = str(int(conversation_id))
    if reset:
        name += f"-new{int(reset)}"
    d = cfg.workspaces_root / name
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _parse_output(stdout: str) -> dict | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):  # tolerate noise before the JSON object
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            return obj
    return None


# Task 0135 (WP6, design 5.2): the chat lane's Anthropic API key never reaches a child process, so
# `claude -p` keeps using the subscription login (an ANTHROPIC_API_KEY in its env would bill the
# key instead). The fast path holds the key in memory only; this is the second guard.
CHILD_ENV_DROP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if "TOKEN" in k or k.startswith("HARBOR_") or k in CHILD_ENV_DROP:
            env.pop(k)
    env["DISABLE_AUTOUPDATER"] = "1"  # never let a job update Claude Code (FDA grant is per binary)
    return env


def _kill_group(proc: subprocess.Popen) -> tuple[str, str]:
    """SIGTERM the whole process group (claude and anything it started), SIGKILL after 10 s."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        return proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return proc.communicate()


def _invoke(
    cfg: WorkerConfig,
    cmd: list[str],
    cwd: Path,
    tick: Tick,
    env: dict[str, str] | None = None,
    timeout_s: int | None = None,
    task: dict | None = None,
    sink=None,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    """Start claude (plus the session flags and env every claude process gets, worker/session.py),
    wait for it while reporting progress, and stop it on timeout or lost lease. `sink` (task 0134):
    a StreamSink fed from stream-json stdout (the command must ask for stream-json)."""
    from agent_harbor.worker import session as claude_session

    sess = claude_session.prepare(cfg, task)
    try:
        if "--system-prompt" in cmd:  # task 0131: chat prompt v2 (worker/chat_prompt.py)
            from agent_harbor.worker import chat_prompt

            chat_prompt.stage_manuals(cfg, task or {}, sess)  # tool manuals as skills
            cmd = chat_prompt.add_tool_index(cmd, sess)
            stdin_text = chat_prompt.fill_capability(stdin_text, sess)
        elif (task or {}).get("kind", "chat") == "chat":
            cmd = _with_tools_brief(cmd, claude_session.tools_brief(sess))
        full_env = claude_session.apply_env(env if env is not None else _child_env(), sess)
        if sink is not None:  # task 0134 (WP5); task 0138: the v2 chat prompt's stdin goes along
            return _run_streaming(cfg, cmd + sess.argv, cwd, tick, full_env, timeout_s, sink, stdin_text)
        if stdin_text is None:  # positional call kept for tests that replace _run
            return _run(cfg, cmd + sess.argv, cwd, tick, full_env, timeout_s)
        return _run(cfg, cmd + sess.argv, cwd, tick, full_env, timeout_s, stdin_text)
    finally:
        sess.cleanup()


def _with_tools_brief(cmd: list[str], text: str) -> list[str]:
    """Task 0065: append the enabled CLI tools to the --append-system-prompt brief (chat only)."""
    if not text or "--append-system-prompt" not in cmd:
        return cmd
    i = cmd.index("--append-system-prompt") + 1
    if i >= len(cmd):
        return cmd
    out = list(cmd)
    out[i] = out[i] + "\n\n" + text
    return out


def _run(
    cfg: WorkerConfig,
    cmd: list[str],
    cwd: Path,
    tick: Tick,
    env: dict[str, str],
    timeout_s: int | None,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    # stdin is never left open: `claude -p` waits 3 s for stdin data when it is not a TTY and
    # nothing arrives (WP0 probe 3c). The v2 chat prompt goes in through an unlinked temp file
    # (no pipe to keep fed while we poll); every other run gets /dev/null (EOF at once).
    stdin_file = None
    if stdin_text is not None:
        import tempfile

        stdin_file = tempfile.TemporaryFile(mode="w+b")
        stdin_file.write(stdin_text.encode("utf-8"))
        stdin_file.seek(0)
    # /dev/null unless there is a prompt to send (WP1's test pins this literal)
    stdin_kw = dict(stdin=subprocess.DEVNULL) if stdin_file is None else dict(stdin=stdin_file)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            **stdin_kw,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
    finally:
        if stdin_file is not None:
            stdin_file.close()  # the child has its own descriptor
    on_pid = getattr(tick, "on_pid", None)  # the daemon journals the PID before waiting
    if on_pid is not None:
        on_pid(proc.pid)
    caf = None
    if cfg.caffeinate and Path(cfg.caffeinate).exists():
        caf = subprocess.Popen(
            [cfg.caffeinate, "-i", "-w", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    run_timeout = timeout_s or cfg.run_timeout_s
    deadline = time.monotonic() + run_timeout
    park_due = getattr(tick, "park_due", None)  # task 0033: the session asked the owner (ask_park)
    try:
        while True:
            try:
                out, err = proc.communicate(
                    timeout=min(cfg.progress_interval_s, max(0.1, deadline - time.monotonic()))
                )
                return proc.returncode, out, err
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    out, err = _kill_group(proc)
                    return -1, out, (err or "") + f"\ntimed out after {run_timeout}s"
                if tick() is False:  # the coordinator gave the task to someone else
                    out, err = _kill_group(proc)
                    return LEASE_LOST, out or "", (err or "") + "\nlease lost; stopped"
                if park_due is not None and park_due():
                    # it asked and kept going past the grace period: stop it; the task is parked
                    # and resumes from this session when he answers (never hold the worker)
                    from agent_harbor.worker.ask_park import PARKED

                    out, err = _kill_group(proc)
                    return PARKED, out or "", (err or "") + "\nasked Owner; session stopped"
    finally:
        if proc.poll() is None:  # never leave claude running behind us
            _kill_group(proc)
        if caf is not None:
            try:
                caf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                caf.terminate()


def _kill_group_wait(proc: subprocess.Popen) -> None:
    """SIGTERM the process group, SIGKILL after 10 s; the pipes are read by the reader threads."""
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 10)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


STREAM_POLL_S = 0.25  # how often a streamed run checks Stop (the sink) between progress ticks


def _run_streaming(
    cfg: WorkerConfig,
    cmd: list[str],
    cwd: Path,
    tick: Tick,
    env: dict[str, str],
    timeout_s: int | None,
    sink,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    """Task 0134 (WP5): like _run, but stdout (stream-json) is read line by line in a thread and
    fed to the StreamSink as it arrives. Stop (sink.stopped: the coordinator answered 409) kills the
    process group within STREAM_POLL_S and counts as a lost lease (the task was cancelled; nothing
    is reported). Returns (code, the whole stdout, stderr) like _run."""
    import threading

    from agent_harbor.worker.stream import StreamJsonParser

    # never the 3 s stdin wait (WP0 probe 3c): /dev/null, or (task 0138, v2 chat prompt) the
    # turn text from an unlinked temp file, same as _run
    stdin_file = None
    if stdin_text is not None:
        import tempfile

        stdin_file = tempfile.TemporaryFile(mode="w+b")
        stdin_file.write(stdin_text.encode("utf-8"))
        stdin_file.seek(0)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL if stdin_file is None else stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=True,
        )
    finally:
        if stdin_file is not None:
            stdin_file.close()  # the child has its own descriptor
    on_pid = getattr(tick, "on_pid", None)
    if on_pid is not None:
        on_pid(proc.pid)
    caf = None
    if cfg.caffeinate and Path(cfg.caffeinate).exists():
        caf = subprocess.Popen(
            [cfg.caffeinate, "-i", "-w", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    parser = StreamJsonParser(sink)
    out_parts: list[str] = []
    err_parts: list[str] = []

    def read_out() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            out_parts.append(line)
            parser.feed(line)

    def read_err() -> None:
        err_parts.append(proc.stderr.read())  # type: ignore[union-attr]

    readers = [threading.Thread(target=f, daemon=True) for f in (read_out, read_err)]
    for t in readers:
        t.start()

    def finish(code: int, note: str = "") -> tuple[int, str, str]:
        for t in readers:
            t.join(timeout=10)
        return code, "".join(out_parts), "".join(err_parts) + note

    run_timeout = timeout_s or cfg.run_timeout_s
    deadline = time.monotonic() + run_timeout
    next_tick = time.monotonic() + cfg.progress_interval_s
    park_due = getattr(tick, "park_due", None)
    try:
        while True:
            try:
                proc.wait(timeout=STREAM_POLL_S)
                return finish(proc.returncode)
            except subprocess.TimeoutExpired:
                pass
            if sink.stopped:  # Stop pressed (or the lease is gone): stop now, report nothing
                _kill_group_wait(proc)
                return finish(LEASE_LOST, "\nstopped by Owner")
            now = time.monotonic()
            if now >= deadline:
                _kill_group_wait(proc)
                return finish(-1, f"\ntimed out after {run_timeout}s")
            if now >= next_tick:
                next_tick = now + cfg.progress_interval_s
                if tick() is False:
                    _kill_group_wait(proc)
                    return finish(LEASE_LOST, "\nlease lost; stopped")
            if park_due is not None and park_due():
                from agent_harbor.worker.ask_park import PARKED

                _kill_group_wait(proc)
                return finish(PARKED, "\nasked Owner; session stopped")
    finally:
        if proc.poll() is None:  # never leave claude running behind us
            _kill_group_wait(proc)
        if caf is not None:
            try:
                caf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                caf.terminate()


def _lease_lost_result(version: str | None) -> RunResult:
    return RunResult(
        False, None, "lease lost; claude stopped", None, None, None, None, version, lease_lost=True
    )


SUMMARY_PROMPT = (
    "Summarize this conversation so that a fresh session can continue it without the transcript. "
    "Use three short sections: Decisions (what was decided, with dates if known), Open items "
    "(unresolved questions and next steps), References (files, tasks, commits, links mentioned). "
    "At most 400 words. Reply with the summary only."
)


def summarize_session(
    cfg: WorkerConfig,
    task: dict,
    session: str,
    brief: str,
    cwd: Path,
    dirs: list[str],
    tick: Tick,
    system: str | None = None,
) -> tuple[dict | None, bool]:
    """Rollover step 1: ask the old session for its own summary (read-only).
    Returns ({from_session_id, text} or None if it failed, lease_lost). `system`: the v2 chat
    system prompt (task 0131); the summary request then goes on stdin."""
    if system is not None:
        cmd = build_command(cfg, "", session, "", dirs, system_prompt=system)
        code, out, err = _invoke(cfg, cmd, cwd, tick, task=task, stdin_text=SUMMARY_PROMPT)
    else:
        code, out, err = _invoke(
            cfg, build_command(cfg, SUMMARY_PROMPT, session, brief, dirs), cwd, tick, task=task
        )
    if code == LEASE_LOST:
        return None, True
    data = _parse_output(out)
    text = (data or {}).get("result")
    if code != 0 or data is None or data.get("is_error") or not isinstance(text, str) or not text.strip():
        return None, False
    return {"from_session_id": session, "text": text.strip()[:20_000]}, False


def run_task(cfg: WorkerConfig, task: dict, agent_label: str, tick: Tick = lambda: True) -> RunResult:
    from agent_harbor.worker import stream as streaming
    from agent_harbor.worker.context import build_context

    started = _utc_now()
    # task 0134 (WP5): a streamed chat turn (lease `stream`, daemon attached a StreamPoster)
    sink = streaming.sink_of(tick) if task.get("stream") else None
    if isinstance(sink, streaming.NullSink):
        sink = None
    # task 0143b: no turn limit (the failure record's turn_limit field stays None)
    limit = None
    try:
        version = check_version(cfg)
    except VersionMismatch as e:
        return RunResult(
            False, None, str(e), None, None, None, None, None,
            failure={"subtype": "version_mismatch", "turn_limit": limit},
        )
    # WP4: a project-bound topic runs in that project's folder with its CLAUDE.md/README loaded
    from agent_harbor.worker.project_workdir import WorkdirRefused, project_context, resolve_workdir

    proj_text, proj_prov = ("", [])
    try:
        workdir = resolve_workdir(cfg, task)
        if workdir is not None:
            proj_text, proj_prov = project_context(workdir, str(task["workdir"].get("name") or workdir.name))
            proj_text = "\n\n" + proj_text
    except WorkdirRefused as e:
        return RunResult(
            False, None, f"project folder refused: {e}", None, None, None, None, version,
            failure={"subtype": "workdir_refused", "turn_limit": limit},
        )
    reset = task.get("conversation_reset")
    cwd = workdir if workdir is not None else conversation_dir(cfg, task["conversation_id"], reset)
    task = attachments.prepare(task, cwd)  # task 0137 (WP8): a chat photo -> ./attachments/<name>
    base_brief = system_brief(task, agent_label)
    # task 0131 (chat prompt v2): plain chat turns replace the system prompt (persona + profile +
    # tool index) and send the per-turn context with his message on stdin (worker/chat_prompt.py)
    from agent_harbor.worker import chat_prompt

    system = chat_prompt.system_prompt(task, agent_label) if chat_prompt.use_v2(task) else None
    session = task.get("session_id")
    dirs = approved_add_dirs(cfg, task.get("project_dirs"))
    fresh = None
    roll = task.get("rollover") or {}
    if session and roll.get("from_session_id") == session:
        fresh, lost = summarize_session(cfg, task, session, base_brief, cwd, dirs, tick, system)
        if lost or tick() is False:
            return _lease_lost_result(version)
        if fresh is not None:
            session = None  # continue in a fresh session seeded with the summary; the old id is kept
    ctx = build_context(
        task, budget_chars=cfg.context_budget_chars, resuming=bool(session), fresh_summary=fresh,
        session_id=session, brief_in_prompt=system is not None,
    )
    ctx.provenance.extend(proj_prov)
    cmd, stdin_text = _turn_command(
        cfg, task, session, base_brief, ctx.text + proj_text, dirs, system, stream=sink is not None
    )
    from agent_harbor.worker.ask_park import PARKED, ParkWatch

    tick = ParkWatch(cfg, task, tick)  # task 0033: stops a session that keeps going after it asked
    code, out, err = _invoke(cfg, cmd, cwd, tick, task=task, sink=sink, stdin_text=stdin_text)
    if code == LEASE_LOST:
        return _lease_lost_result(version)
    if code == PARKED:  # no JSON result: the daemon reports the question (session id from the hook)
        return RunResult(
            True, None, None, session, None, None, None, version, context=ctx.report()
        )
    data = _parse_output(out)
    if session and (data is None or data.get("is_error")) and "No conversation found" in (err + out):
        # the stored session is gone from this machine: start a new one (the old id stays recorded)
        if tick() is False:
            return _lease_lost_result(version)
        ctx = build_context(
            task, budget_chars=cfg.context_budget_chars, resuming=False, brief_in_prompt=system is not None
        )
        ctx.provenance.extend(proj_prov)
        cmd, stdin_text = _turn_command(
            cfg, task, None, base_brief, ctx.text + proj_text, dirs, system, stream=sink is not None
        )
        code, out, err = _invoke(cfg, cmd, cwd, tick, task=task, sink=sink, stdin_text=stdin_text)
        if code == LEASE_LOST:
            return _lease_lost_result(version)
        if code == PARKED:  # the fresh session asked (review fix 10): report it as parked; the
            # session id is the new one, recorded by the hook (the stored one is gone)
            return RunResult(True, None, None, None, None, None, None, version, context=ctx.report())
        data = _parse_output(out)
    if data is None:
        tail = (err or "").strip().splitlines()[-3:]
        return RunResult(
            False,
            None,
            f"claude exited {code} without JSON output: {' | '.join(tail)}"[:2000],
            None,
            None,
            None,
            None,
            version,
            context=ctx.report(),
            failure=failure_report(cfg, task, None, code, limit, started, None, cwd),
        )
    is_error = bool(data.get("is_error")) or code != 0
    result = data.get("result")
    error = None
    if is_error:
        # task 0127 fix 1: the reason (often only in `result`) cleaned and secret-masked
        error = session_error("claude run", {**data, "is_error": True}, code, None)[:2000]
    return RunResult(
        ok=not is_error,
        result=result if isinstance(result, str) else None,
        error=error,
        session_id=data.get("session_id"),
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        claude_version=version,
        raw=data,
        context=ctx.report(),
        summary=fresh if fresh is not None and data.get("session_id") != fresh["from_session_id"] else None,
        context_tokens=context_tokens(data),
        failure=failure_report(cfg, task, data, code, limit, started, data.get("session_id"), cwd)
        if is_error
        else None,
    )


def _turn_command(
    cfg: WorkerConfig,
    task: dict,
    session: str | None,
    base_brief: str,
    context_text: str,
    dirs: list[str],
    system: str | None,
    stream: bool = False,
) -> tuple[list[str], str | None]:
    """(command, stdin text) of one turn: the v2 chat prompt (system replaced, context + message
    on stdin) or the old append brief (context in the brief, message on the command line)."""
    if system is not None:
        from agent_harbor.worker import chat_prompt

        cmd = build_command(cfg, "", session, "", dirs, stream=stream, system_prompt=system)
        return cmd, chat_prompt.turn_message(task, context_text)
    brief = base_brief + "\n\n" + context_text
    return build_command(cfg, task["prompt"], session, brief, dirs, stream=stream), None


# ---- task 0100 (F1): what the failure record needs (no arguments, no secrets) ---------------------

AUDIT_TAIL_BYTES = 4 * 1024 * 1024  # the audit log is read from its end only
TRANSCRIPT_TAIL_BYTES = 512 * 1024
LAST_MESSAGE_CAP = 1000


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _tail_lines(path: Path, nbytes: int) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            raw = f.read(nbytes)
    except OSError:
        return []
    lines = raw.decode("utf-8", "replace").splitlines()
    return lines[1:] if size > nbytes else lines  # the first line may be cut


def audit_tools(log_path: Path, task_id, since: str) -> tuple[list[dict], str | None]:
    """(tools [{name, count}], last tool) of this task's session since `since`, from the worker's
    own audit log (the PreToolUse hook writes one JSON line per call). Names only: no arguments."""
    from agent_harbor import failures

    names: list[str] = []
    tid = str(task_id)
    for line in _tail_lines(Path(log_path), AUDIT_TAIL_BYTES):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or str(rec.get("task")) != tid or str(rec.get("ts") or "") < since:
            continue
        names.extend(failures.tool_names(rec.get("tool"), rec.get("input")))
    return failures.count_tools(names), (names[-1] if names else None)


def transcript_path(cwd: Path, session_id: str) -> Path:
    """Where Claude Code keeps a session's transcript: ~/.claude/projects/<cwd, non-alphanumerics
    as '-'>/<session id>.jsonl."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    return Path.home() / ".claude" / "projects" / slug / f"{session_id}.jsonl"


def last_assistant_text(cwd: Path | None, session_id: str | None) -> str | None:
    """The session's last assistant text (capped), from the end of its transcript. Best effort."""
    if not cwd or not session_id or not re.fullmatch(r"[A-Za-z0-9-]{8,100}", str(session_id)):
        return None
    for line in reversed(_tail_lines(transcript_path(cwd, session_id), TRANSCRIPT_TAIL_BYTES)):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
        texts = [
            c.get("text") for c in (content or []) if isinstance(c, dict) and c.get("type") == "text"
        ] if isinstance(content, list) else ([content] if isinstance(content, str) else [])
        text = "\n".join(t for t in texts if isinstance(t, str) and t.strip())
        if text.strip():
            return text.strip()[:LAST_MESSAGE_CAP]
    return None


def failure_report(
    cfg: WorkerConfig, task: dict, data: dict | None, code: int, limit: int | None, started: str,
    session_id: str | None, cwd: Path | None,
) -> dict:
    """num_turns, the limit, subtype, exit code, the last assistant message (capped 1,000) and the
    tools tried (names + counts) for the coordinator's run_failure record. Never raises."""
    out: dict = {"turn_limit": limit, "exit_code": code}
    try:
        d = data or {}
        for k, key in (("subtype", "subtype"), ("terminal_reason", "terminal_reason")):
            if isinstance(d.get(key), str):
                out[k] = d[key][:100]
        if isinstance(d.get("num_turns"), int):
            out["num_turns"] = d["num_turns"]
        tools, last = audit_tools(cfg.audit_log_path, task.get("task_id"), started)
        if tools:
            out["tools"], out["last_tool"] = tools, last
        msg = last_assistant_text(cwd, session_id)
        if msg is None and isinstance(d.get("result"), str) and d["result"].strip():
            msg = d["result"].strip()[:LAST_MESSAGE_CAP]
        if msg:
            out["last_message"] = msg
    except Exception:  # noqa: BLE001 - the report is best effort; the failure itself is reported
        pass
    return out
