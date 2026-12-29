"""Worker side of the profile learning job (task 0070; the design notes). Mini worker only.

One engine task (capability engine_email, lease mode "style"; the lease is built by the
coordinator in engine/profile_path.py, never from model text):

1. read the owner's own sent mail after the cursor from Mail's store (connectors/mail_store.scan_sent:
   child process, read-only, allowlisted accounts, only FROM his owner addresses, quotes and
   forwards stripped, sampled across time, recipients and languages, at most `limit`);
2. send it in batches of 25 to the restricted session (engine/style.py: same flags as triage, no
   tools at all, prompt on stdin, JSON schema out), with his current profile and his unused
   corrections in the first batch;
3. merge the sessions' observations into proposed changes and report them.

The report carries proposals, counts and costs only: never an email body, subject or address
(decision 13). The coordinator records the proposals as pending; nothing changes in the profile
until the owner taps Approve. No session, dollar or daily cap (task 0143b): every batch of the
sample is read; the per-session timeout stays.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
from pathlib import Path

from agent_harbor.awareness.models import check_lease_model  # task 0077
from agent_harbor.claude_result import session_error
from agent_harbor.connectors import mail_store as MS
from agent_harbor.connectors._subproc import ConnectorTimeout
from agent_harbor.engine import probe_mail as P
from agent_harbor.engine import style as ST
from agent_harbor.engine import triage as T
from agent_harbor.worker import engine_email as E
from agent_harbor.worker.runner_claude import _parse_output

log = logging.getLogger("agent_harbor.engine.profile_worker")

DAY_S = 86400


def run_restricted(
    prompt: str,
    *,
    claude_bin: str,
    work_root: Path,
    model: str,
    timeout_s: int,
    tick=lambda: True,
) -> tuple[object, dict]:
    """One restricted session (triage's flags, STYLE_SCHEMA). Returns (answer, claude's JSON).
    Raises ST.StyleError."""
    cmd = T.build_command(claude_bin, model, ST.SYSTEM_PROMPT, schema=ST.STYLE_SCHEMA)
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cwd = Path(tempfile.mkdtemp(prefix="style-", dir=work_root))  # empty, 0700, removed below
    try:
        code, out, err = E._invoke_triage(cmd, prompt, cwd, timeout_s, tick, 5.0)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if code is None:
        raise ST.StyleError("lease lost; stopped")
    data = _parse_output(out or "")
    if data is None or code != 0 or data.get("is_error"):
        raise ST.StyleError(session_error("style session", data, code, err))
    answer = data.get("structured_output")
    if answer is None:
        answer = data.get("result")
    return answer, data


def run_style(cfg, eng: dict, s: E.EngineSettings, tick, runner=run_restricted):
    """Entry point from engine_email.run_engine_task for mode "style". Never raises."""
    rep: dict = {
        "mode": "style",
        "job_id": eng.get("job_id"),
        "run_id": eng.get("run_id"),
        "person": eng.get("person"),
        "proposals": [],
        "analysed": 0,
        "candidates": 0,
        "skipped": 0,
        "sessions": 0,
        "failed_sessions": 0,
        "dropped": 0,
        "cost_usd": 0.0,
        "newest": None,
        "corrections_used": [],
        "by_lang": {},
    }
    failing = {k for k, v in (eng.get("connectors") or {}).items() if v == "failing"}
    if "mail_store" in failing:
        rep["retry"] = "mail store connector failing"
        return E._result(True, rep)
    enabled, accounts = P.read_allowlist(s.allowlist)
    if not enabled:
        rep["retry"] = "mail allowlist not enabled"
        return E._result(True, rep)
    ok, why = E._memory_ok(s)
    if not ok:
        rep["retry"] = f"memory: {why}"
        return E._result(True, rep)

    since = eng.get("since")
    if since is None:  # first run: the backfill window
        since = int(time.time() - int(eng.get("backfill_days") or 365) * DAY_S)
    try:
        scan = MS.scan_sent(
            sorted(accounts),
            int(since),
            owner_addresses=P.read_owner_addresses(s.allowlist),
            limit=int(eng.get("limit") or MS.SENT_MAX),
            mail_root=s.mail_root,
        )
    except MS.MailStoreBusy:
        rep["retry"] = "mail store busy"
        return E._result(True, rep)
    except ConnectorTimeout as e:
        return E._result(False, rep, f"mail store read timed out: {e}"[:300])
    except (MS.MailStoreFormatChanged, MS.MailStoreUnavailable, MS.MailStoreConfigError) as e:
        rep["connectors"] = {"mail_store": {"state": "failing", "reason": str(e)[:300]}}
        return E._result(False, rep, str(e)[:300])
    rep.update(candidates=scan.candidates, skipped=scan.skipped, sent_boxes=scan.sent_boxes)
    for m in scan.messages:
        rep["by_lang"][m.lang] = rep["by_lang"].get(m.lang, 0) + 1
    corrections = [c for c in eng.get("corrections") or [] if isinstance(c, dict)]
    if not scan.messages and not corrections:
        rep["newest"] = scan.newest
        return E._result(True, rep)

    emails = [ST.Email(m.lang, m.audience, m.n_to, m.n_cc, m.subject, m.body) for m in scan.messages]
    batches = [emails[i : i + ST.BATCH_SIZE] for i in range(0, len(emails), ST.BATCH_SIZE)] or [[]]
    # task 0077: the lease's model, checked against the policy again before Claude starts
    model = check_lease_model(eng.get("model") or ST.DEFAULT_MODEL, "profile_learn")
    rep["model"] = model  # task 0077: engine_usage.model
    profile_text = str(eng.get("profile") or "")
    results: list[list[dict]] = []
    first_ok = False
    for i, batch in enumerate(batches):
        if tick() is False:
            return E._result(False, rep, "lease lost")
        prompt = ST.build_prompt(batch, profile_text, corrections if i == 0 else [])
        rep["sessions"] += 1
        try:
            answer, data = runner(
                prompt,
                claude_bin=cfg.claude_bin,
                work_root=s.state_dir / "tmp",
                model=model,
                timeout_s=int(eng.get("timeout_s") or ST.DEFAULT_TIMEOUT_S),
                tick=tick,
            )
            cost = data.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                rep["cost_usd"] = round(rep["cost_usd"] + float(cost), 6)
            obs, dropped = ST.parse_output(answer, [e.body for e in batch])
        except ST.StyleError as e:
            rep["failed_sessions"] += 1
            log.info("style session %d failed: %s", i + 1, e)
            continue
        rep["dropped"] += dropped
        rep["analysed"] += len(batch)
        results.append(obs)
        if i == 0:
            first_ok = True
    if rep["sessions"] and rep["failed_sessions"] == rep["sessions"]:
        # nothing learned: the cursor stays, the corrections stay unused, the run counts as failed
        return E._result(False, rep, "every style session failed", cost=rep["cost_usd"])
    rep["proposals"] = ST.merge(results)
    if first_ok:
        rep["corrections_used"] = [int(c["id"]) for c in corrections if isinstance(c.get("id"), int)]
    # The sample stands for the period: the cursor moves to the newest sent message (the next
    # weekly run reads only newer mail).
    rep["newest"] = scan.newest
    rep["cut"] = False  # task 0143b: no cap cuts a run short any more (field kept for the report)
    return E._result(True, rep, cost=rep["cost_usd"])
