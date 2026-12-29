"""Task 0143b: no caps on agent work (by design).

Guards that fail if a cap comes back:
- no per-run dollar flag or turn-limit flag on any Claude Code command line in src/;
- no settings registry key for a turn limit, a per-day / per-hour count or a budget, other than
  the $100/month API guard (and its credit display) and the push attention policy;
- no per-run USD constant (heuristic grep);
- subscription (notional) costs never count toward the $100 guard, and /usage shows the two lines;
- the triage / restricted session argv carries no limit flags;
- task 0144: exactly three SAFETY LIMITS exist (family writes 5 a day, agent incident closes 5 an
  hour, untrusted proposals 60 a run), and no other count-cap-shaped constant appears in src/
  (an allowlist of today's sizes, batches and courtesy bounds; a new one fails here).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent_harbor.db.repository import Database

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

# The flag strings are built so this file itself never contains them literally.
BUDGET_FLAG = "--max-" + "budget-usd"
TURNS_FLAG = "--max-" + "turns"


def _src_files():
    return [p for p in SRC.rglob("*") if p.is_file() and p.suffix in (".py", ".json", ".md", ".sh", ".txt")]


def test_no_budget_or_turn_flag_anywhere_in_src():
    hits = []
    for p in _src_files():
        text = p.read_text(errors="replace")
        for flag in (BUDGET_FLAG, TURNS_FLAG):
            if flag in text:
                hits.append(f"{p.relative_to(ROOT)}: {flag}")
    assert hits == [], hits


# Recognising Claude Code's own error subtypes (an old record, a CLI default) is classification, not
# a cap: failures.py keeps its patterns for `error_max_budget*` / `error_max_turns`.
_ALLOWED_MAX_BUDGET = re.compile(r"error_max_budget")


def test_no_per_run_usd_constant_or_max_budget_in_src():
    pat = re.compile(
        r"_BUDGET_USD\b|BUDGET_USD\s*=|max_budget|TURN_CAP|_SESSION_USD|RUN_USD\s*=|SESSION_USD\s*="
    )
    hits = []
    for p in SRC.rglob("*.py"):
        for n, line in enumerate(p.read_text().splitlines(), 1):
            if pat.search(line) and not _ALLOWED_MAX_BUDGET.search(line):
                hits.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()}")
    assert hits == [], hits


def test_no_cap_keys_in_the_settings_registry():
    from agent_harbor.awareness import settings_registry as REG

    keys = [k.key for k in REG.KEYS]
    assert len(keys) > 20
    allowed = {
        "budget.api_monthly_usd",  # the ONLY dollar guard: direct API spend per month
        "budget.api_monthly_credit_usd",  # display only (usage page credits panel), never a cap
        "push.max_per_hour",  # attention policy: over it pushes wait for the digest (never dropped)
        "push.max_per_day",
    }
    cap = re.compile(r"max_turns|max_per_day|per_hour|per_day|budget|max_sessions|_cap\b")
    bad = sorted(k for k in keys if cap.search(k) and k not in allowed)
    assert bad == [], bad


def test_triage_and_restricted_argv_have_no_limits():
    from agent_harbor.engine import triage as T

    for cmd in (T.build_command("/x/claude", "sonnet"), T.build_text_command("/x/claude", "opus")):
        assert BUDGET_FLAG not in cmd and TURNS_FLAG not in cmd
        assert "--tools" in cmd and "--strict-mcp-config" in cmd  # the restrictions stay


def test_worker_chat_dev_review_argv_have_no_limits(tmp_path):
    from agent_harbor.worker import runner_claude, runner_dev, runner_review
    from agent_harbor.worker.settings import WorkerConfig

    cfg = WorkerConfig()
    cmds = [
        runner_claude.build_command(cfg, "hi", None, "brief"),
        runner_claude.build_command(cfg, "", None, "", system_prompt="P", stream=True),
        runner_dev.build_command(cfg, {"prompt": "do it"}, tmp_path, "brief"),
        runner_review.build_command(cfg, {"prompt": "x"}, tmp_path, "review", "brief"),
    ]
    for cmd in cmds:
        assert BUDGET_FLAG not in cmd and TURNS_FLAG not in cmd, cmd
    for name in ("max_turns", "max_budget_usd", "dev_max_turns", "review_max_turns", "plan_max_turns"):
        assert not hasattr(cfg, name), name


def test_engine_budget_never_refuses(tmp_path):
    from agent_harbor.engine import budget as B

    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    try:
        B.configure("UTC")
        now = db.clock()
        for _ in range(500):  # far past the old 80-run / $10 daily cap
            B.record(
                db, caller="shelly", scope="personal", owner="owner", kind="triage_mail",
                job_id=None, run_id=None, task_id=None, cost=1.0,
            )
        b = B.model_allowed(db, "owner", now)
        assert b["model_ok"] is True and b["runs"] == 500
        assert "cap_runs" not in b and "cap_usd" not in b
        lines = B.usage_lines(db, "owner", 7)
        assert not any("$" in x for x in lines), lines  # notional dollars are never shown as spend
    finally:
        db.close()


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "agent.sqlite")
    d.migrate()
    yield d
    d.close()


def test_subscription_costs_never_count_toward_the_api_guard_and_usage_shows_two_lines(db):
    from agent_harbor.usage import budget as UB
    from agent_harbor.usage import ledger as L
    from agent_harbor.usage import summary

    # a lot of notional (subscription) dollars on every claude -p path, and $3 of real API spend
    for i, path in enumerate(("chat_cli", "handoff", "batch", "dev", "review", "other") * 5):
        L.record_call(
            db, path=path, model="claude-opus-5-5", cost_kind="notional", cost_usd=50.0, task_id=100 + i
        )
    L.record_call(
        db, path="fast", model="claude-sonnet-5-5", cost_kind="real", cost_usd=None,
        usage=L.Usage(input_tokens=1_000_000, output_tokens=100_000), task_id=1,
    )
    st = UB.status(db)
    assert st.spent_usd == pytest.approx(3.0)  # 1M in x $2 + 100k out x $10 = $3; $1,500 notional ignored
    assert st.level == "ok" and st.fast_path_allowed and st.budget_usd == 100
    text = summary.text(db)
    assert "API (billed): $3.00 of $100 this month" in text
    assert "Subscription runs (not billed): 30 runs this month" in text
    assert "$1500" not in text and "$1,500" not in text and "$50" not in text


# ---- Telegram: flood control and network errors never drop a message (task 0143b) ----------------


class _FlakyBot:
    """Wraps the harness FakeBot's _post: raise `err` for sendMessage while `left` > 0, or for every
    sendMessage that carries a reply_markup / a parse mode when `only_formatted`."""

    def __init__(self, bot, err, left=10**6, only_formatted=False):
        self.bot, self.err, self.left, self.only_formatted = bot, err, left, only_formatted
        self.orig = bot._post

    async def __call__(self, endpoint, data=None, **kw):
        if endpoint == "sendMessage":
            formatted = bool((data or {}).get("reply_markup") or (data or {}).get("parse_mode"))
            if (self.only_formatted and formatted) or (not self.only_formatted and self.left > 0):
                self.left -= 1
                raise self.err
        return await self.orig(endpoint, data, **kw)


def _patch(bot, flaky):
    with bot._unfrozen():
        bot._post = flaky


async def test_network_errors_never_drop_an_outbound_message(tmp_path):
    from phase1_helpers import AUTH, Harness
    from telegram.error import NetworkError

    from agent_harbor.gateway.telegram_gateway import MAX_SEND_ATTEMPTS

    h = Harness(tmp_path)
    await h.start()
    _patch(h.bot, _FlakyBot(h.bot, NetworkError("connection reset"), left=MAX_SEND_ATTEMPTS * 3))
    h.service.reply(AUTH, None, "still here")
    for _ in range(MAX_SEND_ATTEMPTS * 3):
        await h.gw.flush_outbox()
        row = [r for r in h.db.outbound() if "still here" in r["text"]][-1]
        assert row["status"] == "pending"
    await h.gw.flush_outbox()
    row = [r for r in h.db.outbound() if "still here" in r["text"]][-1]
    assert row["status"] == "sent" and row["attempts"] >= MAX_SEND_ATTEMPTS * 3


async def test_a_429_waits_and_is_never_counted_toward_a_drop(tmp_path):
    from phase1_helpers import AUTH, Harness
    from telegram.error import RetryAfter

    h = Harness(tmp_path)
    await h.start()
    _patch(h.bot, _FlakyBot(h.bot, RetryAfter(0), left=1))
    h.service.reply(AUTH, None, "after the flood wait")
    await h.gw.flush_outbox()
    row = [r for r in h.db.outbound() if "after the flood wait" in r["text"]][-1]
    assert row["status"] == "pending"
    h.gw._send_not_before = 0.0  # the wait is over
    await h.gw.flush_outbox()
    row = [r for r in h.db.outbound() if "after the flood wait" in r["text"]][-1]
    assert row["status"] == "sent"


async def test_a_deterministic_400_falls_back_to_plain_text_instead_of_dropping(tmp_path):
    from phase1_helpers import AUTH, Harness
    from telegram.error import BadRequest

    from agent_harbor.gateway.telegram_gateway import MAX_SEND_ATTEMPTS

    h = Harness(tmp_path)
    await h.start()
    # Telegram refuses every formatted send (bad buttons, say); a plain send goes through
    _patch(h.bot, _FlakyBot(h.bot, BadRequest("Button_data_invalid"), only_formatted=True))
    h.service.reply(AUTH, None, "**the answer** you asked for")
    for _ in range(MAX_SEND_ATTEMPTS):
        await h.gw.flush_outbox()
    row = [r for r in h.db.outbound() if "the answer" in r["text"]][-1]
    assert row["status"] == "sent"
    last = h.bot.sent()[-1]
    assert "the answer" in last["text"] and not last.get("parse_mode") and not last.get("reply_markup")


# ---- task 0144: the three safety limits, and nothing else ----------------------------------------

# The owner, 2026-11-17: these three guard actions untrusted input triggers on its own; they are the
# only limits allowed back. (module path under src/, constant) -> value.
SAFETY_LIMITS = {
    ("agent_harbor/engine/executor.py", "FAMILY_WRITES_PER_DAY_SAFETY_LIMIT"): 5,
    ("agent_harbor/engine/executor.py", "PROPOSALS_PER_RUN_SAFETY_LIMIT"): 60,
    ("agent_harbor/incidents.py", "AGENT_CLOSES_PER_HOUR_SAFETY_LIMIT"): 5,
}

# Count-cap-shaped names (per hour / day / run / item / recipient, *_CAP(S), MAX_ACTIVE, ...). The
# 0143b caps had these shapes (WRITE_CAPS, SHARED_CAP, AGENT_CLOSES_PER_HOUR, MAX_PROPOSALS, ...).
_CAP_NAME = re.compile(
    r"^\s*([A-Z][A-Z0-9_]*(?:_CAPS?|PER_HOUR|PER_DAY|PER_RUN|PER_ITEM|PER_KIND|PER_LIST|PER_RECIPIENT"
    r"|PER_SOURCE|PER_PERSON|PER_TICK|_DAILY|_HOURLY|SAFETY_LIMIT|MAX_PROPOSALS\w*|MAX_REPLIES"
    r"|MAX_ACTIVE\w*|MAX_PENDING|MAX_SUBTASKS|MAX_CHILDREN|MAX_RUNS\w*|MAX_WRITES\w*|MAX_CLOSES\w*))"
    r"\s*(?::[^=]*)?=(?!=)"
)

# Not work caps (0143b "Kept, and why"): text/field sizes, batch sizes whose rest carries over,
# attention policy, storage hygiene, a free provider's courtesy limit, sampling sizes.
NOT_WORK_CAPS = {
    ("agent_harbor/awareness/attention.py", "MAX_PER_TICK"),  # batch per tick, rest next tick
    ("agent_harbor/awareness/attention.py", "MAX_PER_DAY"),  # push policy: over it -> digest
    ("agent_harbor/awareness/memory.py", "MAX_ACTIVE_PER_PERSON"),  # storage hygiene
    ("agent_harbor/awareness/memory_backfill.py", "MAX_PER_SOURCE"),  # one-time card size
    ("agent_harbor/browser/host.py", "TEXT_CAP"),
    ("agent_harbor/claude_result.py", "DETAIL_CAP"),
    ("agent_harbor/connectors/mail_store.py", "SENT_PER_RECIPIENT"),  # style sample size
    ("agent_harbor/connectors/messages_store.py", "TEXT_CAP"),
    ("agent_harbor/connectors/messages_store.py", "CONTEXT_CAP"),
    ("agent_harbor/engine/executor.py", "STRANGER_URGENCY_CAP"),  # an urgency level, not a count
    ("agent_harbor/engine/web.py", "MAX_PDFS_PER_RUN"),  # batch, rest next check
    ("agent_harbor/failures.py", "REQUEST_CAP"),
    ("agent_harbor/failures.py", "ERROR_CAP"),
    ("agent_harbor/failures.py", "LAST_MESSAGE_CAP"),
    ("agent_harbor/failures.py", "TOOLS_CAP"),
    ("agent_harbor/failures.py", "TOOL_NAME_CAP"),
    ("agent_harbor/failures.py", "SHORT_ERROR_CAP"),
    ("agent_harbor/files/lanes/audio_runner.py", "ACTIVE_PER_TICK"),
    ("agent_harbor/files/lanes/audio_runner.py", "HANDOFF_PER_TICK"),
    ("agent_harbor/messages.py", "CARDS_PER_TICK"),
    ("agent_harbor/travel.py", "MAX_CARDS_PER_TICK"),
    ("agent_harbor/weather.py", "MAX_CALLS_PER_HOUR"),  # the free provider's courtesy limit
    ("agent_harbor/worker/fast_tools.py", "OUTPUT_CAP"),
    ("agent_harbor/worker/merge_confirm.py", "READ_NOTES_CAP"),
    ("agent_harbor/worker/runner_claude.py", "LAST_MESSAGE_CAP"),
}


def _cap_shaped_constants() -> dict[tuple[str, str], str]:
    out = {}
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(SRC).as_posix()
        for line in p.read_text().splitlines():
            m = _CAP_NAME.match(line)
            if m:
                out[(rel, m.group(1))] = line.strip()
    return out


def test_only_the_three_safety_limits_and_no_other_cap_constant():
    found = _cap_shaped_constants()
    allowed = set(SAFETY_LIMITS) | NOT_WORK_CAPS
    unexpected = sorted(f"{k[0]}: {v}" for k, v in found.items() if k not in allowed)
    assert unexpected == [], "a new cap-shaped constant (task 0143b: no caps; 0144: only 3 safety limits)"
    assert [k for k in SAFETY_LIMITS if k not in found] == []  # all three present
    assert sorted(k for k in found if k[1].endswith("SAFETY_LIMIT")) == sorted(SAFETY_LIMITS)


def test_safety_limit_values_and_labels():
    import importlib

    for (rel, name), value in SAFETY_LIMITS.items():
        mod = importlib.import_module(rel[: -len(".py")].replace("/", "."))
        assert getattr(mod, name) == value, (rel, name)
        assert "SAFETY LIMIT" in (SRC / rel).read_text(), rel  # labelled in the code


def test_the_removed_caps_stay_removed():
    """The 0143b removals that are not one of the three safety limits."""
    from agent_harbor import incidents as I
    from agent_harbor.awareness import list_routing as LR
    from agent_harbor.engine import executor as X
    from agent_harbor.engine import triage as T

    for mod, names in (
        (X, ("WRITE_CAPS", "MAX_PROPOSALS", "MAX_PER_ITEM", "MAX_REPLIES")),
        (T, ("MAX_PROPOSALS", "MAX_PER_ITEM")),
        (LR, ("SHARED_CAP", "PRIVATE_CAP", "daily_cap", "writes_today")),
        (I, ("AGENT_CLOSES_PER_HOUR",)),
    ):
        for n in names:
            assert not hasattr(mod, n), f"{mod.__name__}.{n}"
    # the default role (his own Home list / calendar) has no daily limit
    ds = X.decide(
        [{"type": "reminder", "item": "m1", "title": f"D{i}", "when": "2099-01-02"} for i in range(30)],
        [X.Item("m1", "<a@x>", "acc", "INBOX", "a@b.example", "A", "S")],
        X.Policy(writes_today={"default": 1000}),
    )
    assert {d.level for d in ds} == {"silent"}
