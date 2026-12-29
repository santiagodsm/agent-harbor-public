"""Usage ledger (task 0136, WP7; chat experience design 7.1): one `llm_call` row per model call.

CONTRACT for WP6 (fast path) and the coordinator. Stable from the first WP7 commit:

    record_call(target, *, path, model, cost_kind, usage=None, cost_usd=None,
                agent=None, task_id=None, execution_id=None, conversation_id=None,
                latency_ms=None, ttft_ms=None, status="ok", stop_reason=None,
                message_preview=None, ts=None) -> int | None

- `target` is where the row goes:
    * a `Database` (coordinator side; anything with `.tx()`): the row is inserted, the new id
      returned;
    * any callable `target(row: dict)` (worker side, e.g. `usage.client.UsageClient.post_row`,
      which POSTs to the coordinator's `/v1/usage/calls`): its return value is returned.
- `usage` is the API's `response.usage` (SDK object or dict) or a `Usage`; `usage_from_cli` maps
  a `claude -p` result object. Tokens follow the API split: `input_tokens` excludes cache reads
  and cache writes.
- `cost_kind` has no default (task 0143f): 'real' only for direct Anthropic API spend (the $100/month
  guard counts it), 'notional' for `claude -p` / Claude Code runs on the subscription. A caller that
  forgets it fails at once instead of silently counting subscription work as API money.
- `cost_usd`: leave None for `cost_kind="real"` and the ledger prices the call from
  `model_prices.json` (`compute_cost`); for `notional` pass what Claude Code reported (`total_cost_usd`).
- Never raises: a ledger problem must not break a chat turn. It logs and returns None.
  `build_row` (pure, raises ValueError) is what the tests and the API endpoint validate with.

The budget guard that reads these rows is `usage.budget` (WP6: `BudgetGuard.allows_fast_path()`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

log = logging.getLogger("agent_harbor.usage.ledger")

PATHS = ("fast", "chat_cli", "handoff", "batch", "dev", "review", "other")
COST_KINDS = ("real", "notional")
STATUSES = ("ok", "error", "refusal", "capped", "backfill")
PREVIEW_CHARS = 60


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    web_searches: int | None = None


def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def usage_from_api(u: Any) -> Usage:
    """Map the Messages API `usage` (SDK object or dict). Fields per the WP0 probe (design 10.1 #5):
    input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens,
    cache_creation.{ephemeral_5m_input_tokens, ephemeral_1h_input_tokens},
    server_tool_use.web_search_requests."""
    if isinstance(u, Usage):
        return u
    cc = _get(u, "cache_creation")
    w5 = _int(_get(cc, "ephemeral_5m_input_tokens"))
    w1 = _int(_get(cc, "ephemeral_1h_input_tokens"))
    total_write = _int(_get(u, "cache_creation_input_tokens"))
    if w5 is None and w1 is None and total_write is not None:
        w5 = total_write  # no split reported: the 5-minute TTL is the default (design 5.2)
    return Usage(
        input_tokens=_int(_get(u, "input_tokens")),
        output_tokens=_int(_get(u, "output_tokens")),
        cache_read_tokens=_int(_get(u, "cache_read_input_tokens")),
        cache_write_5m_tokens=w5,
        cache_write_1h_tokens=w1,
        web_searches=_int(_get(_get(u, "server_tool_use"), "web_search_requests")),
    )


def usage_from_cli(result: Any) -> Usage:
    """Map a `claude -p` result object (its `usage` has the API's field names)."""
    return usage_from_api(_get(result, "usage") or {})


# ---- prices -----------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def load_prices() -> dict:
    text = (resources.files("agent_harbor.usage") / "model_prices.json").read_text()
    return json.loads(text)


def _model_prices(model: str | None, prices: dict) -> dict:
    table = prices["models"]
    if model in table:
        return table[model]
    # Unknown model on the real path: price it at the most expensive known rate per field, so the
    # budget guard can only over-count, never under-count.
    log.warning("no price for model %r; using the highest known rates", model)
    fields = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
    return {f: max(p[f] for p in table.values()) for f in fields}


def compute_cost(model: str | None, usage: Usage, prices: dict | None = None) -> float:
    """USD for one API call: tokens x per-MTok rate per class, plus web searches."""
    prices = prices or load_prices()
    p = _model_prices(model, prices)
    mtok = (
        (usage.input_tokens or 0) * p["input"]
        + (usage.output_tokens or 0) * p["output"]
        + (usage.cache_read_tokens or 0) * p["cache_read"]
        + (usage.cache_write_5m_tokens or 0) * p["cache_write_5m"]
        + (usage.cache_write_1h_tokens or 0) * p["cache_write_1h"]
    )
    searches = (usage.web_searches or 0) * prices["web_search_usd_per_1000"] / 1000.0
    return round(mtok / 1_000_000 + searches, 6)


# ---- rows -------------------------------------------------------------------------------------

ROW_FIELDS = (
    "ts", "path", "agent", "task_id", "execution_id", "conversation_id", "model",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens",
    "cache_write_1h_tokens", "web_searches", "cost_usd", "cost_kind", "latency_ms", "ttft_ms",
    "status", "stop_reason", "message_preview",
)  # fmt: skip


def build_row(
    *,
    path: str,
    model: str | None,
    cost_kind: str,
    usage: Any = None,
    cost_usd: float | None = None,
    agent: str | None = None,
    task_id: int | None = None,
    execution_id: int | None = None,
    conversation_id: int | None = None,
    latency_ms: int | None = None,
    ttft_ms: int | None = None,
    status: str = "ok",
    stop_reason: str | None = None,
    message_preview: str | None = None,
    ts: str | None = None,
    prices: dict | None = None,
) -> dict:
    """Validate and complete one ledger row (pure). Raises ValueError on a bad path/kind/status."""
    if path not in PATHS:
        raise ValueError(f"path must be one of {PATHS}")
    if cost_kind not in COST_KINDS:
        raise ValueError(f"cost_kind must be one of {COST_KINDS}")
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    u = usage_from_api(usage) if usage is not None else Usage()
    cost = cost_usd
    if cost is None and cost_kind == "real":
        cost = compute_cost(model, u, prices)
    if cost is not None:
        cost = float(cost)
        if cost < 0 or cost != cost:  # negative or NaN
            raise ValueError("cost_usd must be a non-negative number")
    preview = None
    if message_preview:
        preview = " ".join(str(message_preview).split())[:PREVIEW_CHARS]
    row = {
        "ts": ts,
        "path": path,
        "agent": agent,
        "task_id": _int(task_id),
        "execution_id": _int(execution_id),
        "conversation_id": _int(conversation_id),
        "model": (str(model)[:100] if model else None),
        **asdict(u),
        "cost_usd": cost,
        "cost_kind": cost_kind,
        "latency_ms": _int(latency_ms),
        "ttft_ms": _int(ttft_ms),
        "status": status,
        "stop_reason": (str(stop_reason)[:50] if stop_reason else None),
        "message_preview": preview,
    }
    return row


def insert_row(db: Any, row: dict) -> int | None:
    """Insert a built row (coordinator side). A notional row for an execution already in the ledger
    is ignored (re-delivered completion): returns None then."""
    r = dict(row)
    if not r.get("ts"):
        r["ts"] = db.now()
    cols = ", ".join(ROW_FIELDS)
    marks = ", ".join("?" for _ in ROW_FIELDS)
    with db.tx() as c:
        cur = c.execute(
            f"INSERT OR IGNORE INTO llm_call ({cols}) VALUES ({marks})",
            tuple(r.get(f) for f in ROW_FIELDS),
        )
        return cur.lastrowid if cur.rowcount else None


def record_call(target: Any, *, cost_kind: str, **fields: Any) -> int | None:
    """Record one model call. See the module docstring for the contract. `cost_kind` is required
    (0143f: no default, so nothing lands on the $100 API guard by accident). Never raises once
    called correctly."""
    try:
        row = build_row(cost_kind=cost_kind, **fields)
        if hasattr(target, "tx"):
            return insert_row(target, row)
        if callable(target):
            sink: Callable[[dict], Any] = target
            return sink(row)
        raise TypeError("target must be a Database or a callable sink")
    except Exception:  # noqa: BLE001 - the ledger never breaks the call it records
        log.exception("usage ledger: could not record a %s call", fields.get("path"))
        return None


# ---- claude -p runs (coordinator, inside the completion transaction) ------------------------------


def path_for_task(kind: str | None, lane: str | None) -> str | None:
    """Ledger path of a `claude -p` task. None = no model cost to record (local models)."""
    if kind == "dev":
        return "dev"
    if kind == "review":
        return "review"
    if kind == "chat":
        return "chat_cli" if lane == "chat" else "batch"
    if kind == "local":
        return None
    return "other"


def record_completion(db: Any, agent_id: str, info: dict, report: dict) -> int | None:
    """One notional row per `claude -p` execution (design 7.1), from the worker's completion: cost
    as Claude Code reported it (`total_cost_usd`), tokens from the optional `usage` object. Same
    transaction as the completion; a duplicate completion is ignored (UNIQUE execution_id).
    Never raises."""
    try:
        t = db.task(info["task_id"])
        if t is None:
            return None
        keys = t.keys()
        path = path_for_task(t["kind"], t["lane"] if "lane" in keys else None)
        u = report.get("usage") if isinstance(report.get("usage"), dict) else {}
        cost = report.get("cost_usd")
        if path is None or (cost is None and not u):
            return None
        usage = Usage(**{k: _int(u.get(k)) for k in Usage.__dataclass_fields__})
        return record_call(
            db,
            path=path,
            model=u.get("model") or report.get("model"),
            cost_kind="notional",
            usage=usage,
            cost_usd=cost,
            agent=agent_id,
            task_id=t["task_id"],
            execution_id=info.get("execution_id"),
            conversation_id=t["conversation_id"],
            latency_ms=report.get("duration_ms"),
            status="ok" if report.get("status") == "completed" else "error",
            stop_reason=(report.get("failure") or {}).get("subtype")
            if isinstance(report.get("failure"), dict)
            else None,
            message_preview=t["prompt"] if path == "chat_cli" and "prompt" in keys else None,
        )
    except Exception:  # noqa: BLE001 - never breaks a completion
        log.exception("usage ledger: completion row failed")
        return None


def usage_report(raw: Any) -> dict | None:
    """Worker side: the completion's `usage` object from a `claude -p` result object (`usage` with
    the API's field names; the model from `modelUsage`, the costliest entry). None when absent."""
    if not isinstance(raw, Mapping):
        return None
    u = raw.get("usage")
    if not isinstance(u, Mapping):
        return None
    out = {k: v for k, v in asdict(usage_from_api(u)).items() if v is not None}
    mu = raw.get("modelUsage")
    if isinstance(mu, Mapping) and mu:
        try:
            out["model"] = str(max(mu.items(), key=lambda kv: float((kv[1] or {}).get("costUSD") or 0))[0])[
                :100
            ]
        except (TypeError, ValueError, AttributeError):
            pass
    return out or None
