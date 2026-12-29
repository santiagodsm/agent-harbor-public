"""The read-only usage page (task 0136, WP7; chat experience design 7.2).

Served by the coordinator process as one more uvicorn server on 127.0.0.1:8750 (no new process),
exposed tailnet-only by `tailscale serve --https=8443 --set-path /usage http://127.0.0.1:8750/usage`.

Access: every request must carry a non-empty `Tailscale-User-Login` (tailscale serve sets it for
tailnet users and drops a client-sent copy), equal to `HARBOR_USAGE_TAILNET_LOGIN` (else
`HARBOR_BROWSER_TAILNET_LOGIN`, the browser viewer's setting) when one is set. No header -> 403,
so direct local hits are refused. Limit: a local process on the mini can forge the header on
127.0.0.1; such a process already runs as miniowner and can read agent.sqlite itself.

Switch `usage_page` off -> 404 (checked per request, so turning it on needs no restart).

Server-rendered HTML with inline SVG charts, no JS, read-only SQL on `llm_call`.
`GET /usage/data.json` gives the same numbers.
"""

from __future__ import annotations

import hmac
import html
import logging
import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from agent_harbor.db.repository import iso, parse_iso
from agent_harbor.usage import budget as B

log = logging.getLogger("agent_harbor.usage.page")

HOST = "127.0.0.1"
PORT = 8750
CONSOLE_USAGE_URL = "https://platform.claude.com/usage"
CONSOLE_COST_URL = "https://platform.claude.com/cost"
SWITCH = "usage_page"
CHART_DAYS = 30
TOP_N = 10
LATENCY_DAYS = 7
MAX_SAMPLE = 5000


# ---- numbers ----------------------------------------------------------------------------------------


def _windows(now: datetime, tz: str) -> dict[str, tuple[datetime, datetime]]:
    z = ZoneInfo(tz)
    loc = now.astimezone(z)
    day = datetime(loc.year, loc.month, loc.day, tzinfo=z)
    week = day - timedelta(days=loc.weekday())  # Monday
    _, mstart, mend = B.month_bounds(now, tz)
    tomorrow = datetime.combine((day + timedelta(days=1)).date(), day.timetz())
    return {
        "today": (day.astimezone(UTC), tomorrow.astimezone(UTC)),
        "week": (week.astimezone(UTC), tomorrow.astimezone(UTC)),
        "month": (mstart, mend),
    }


def _by_path_model(db, start: datetime, end: datetime) -> list[dict]:
    rows = db.query(
        "SELECT path, COALESCE(model, '?') model, COUNT(*) calls,"
        " SUM(CASE WHEN cost_kind='real' THEN COALESCE(cost_usd,0) ELSE 0 END) real_usd,"
        " SUM(CASE WHEN cost_kind='notional' THEN COALESCE(cost_usd,0) ELSE 0 END) notional_usd,"
        " SUM(COALESCE(input_tokens,0)+COALESCE(cache_read_tokens,0)+COALESCE(cache_write_5m_tokens,0)"
        "     +COALESCE(cache_write_1h_tokens,0)) in_tok,"
        " SUM(COALESCE(output_tokens,0)) out_tok"
        " FROM llm_call WHERE ts >= ? AND ts < ? GROUP BY path, model ORDER BY real_usd DESC, notional_usd DESC",
        (iso(start), iso(end)),
    )
    return [
        {
            "path": r["path"],
            "model": r["model"],
            "calls": r["calls"],
            "real_usd": round(r["real_usd"] or 0, 4),
            "notional_usd": round(r["notional_usd"] or 0, 4),
            "input_tokens": r["in_tok"] or 0,
            "output_tokens": r["out_tok"] or 0,
        }
        for r in rows
    ]


def _cache_hit(db, start: datetime, end: datetime) -> dict:
    r = db.one(
        "SELECT SUM(COALESCE(input_tokens,0)) i, SUM(COALESCE(cache_read_tokens,0)) cr,"
        " SUM(COALESCE(cache_write_5m_tokens,0)+COALESCE(cache_write_1h_tokens,0)) cw"
        " FROM llm_call WHERE path='fast' AND ts >= ? AND ts < ?",
        (iso(start), iso(end)),
    )
    i, cr, cw = (r["i"] or 0), (r["cr"] or 0), (r["cw"] or 0)
    total = i + cr + cw
    return {"rate": round(cr / total, 4) if total else None, "cache_read": cr, "input": i, "cache_write": cw}


def _pct(values: list[int], q: float) -> int | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def _latency(db, since: datetime) -> dict:
    out = {}
    for path, col in (("fast", "latency_ms"), ("fast_ttft", "ttft_ms"), ("chat_cli", "latency_ms")):
        p = "fast" if path == "fast_ttft" else path
        vals = [
            r[0]
            for r in db.query(
                f"SELECT {col} FROM llm_call WHERE path=? AND ts >= ? AND {col} IS NOT NULL"
                " ORDER BY ts DESC LIMIT ?",
                (p, iso(since), MAX_SAMPLE),
            )
        ]
        out[path] = {"n": len(vals), "p50_ms": _pct(vals, 0.5), "p90_ms": _pct(vals, 0.9)}
    return out


def _top(db, start: datetime, end: datetime) -> list[dict]:
    rows = db.query(
        "SELECT l.ts, l.path, l.model, l.cost_usd, l.cost_kind, l.message_preview, c.title"
        " FROM llm_call l LEFT JOIN conversation c ON c.conversation_id = l.conversation_id"
        " WHERE l.ts >= ? AND l.ts < ? AND l.cost_usd IS NOT NULL"
        " AND l.path IN ('fast', 'chat_cli', 'handoff')"
        " ORDER BY l.cost_usd DESC LIMIT ?",
        (iso(start), iso(end), TOP_N),
    )
    return [
        {
            "ts": r["ts"],
            "path": r["path"],
            "model": r["model"],
            "cost_usd": round(r["cost_usd"], 4),
            "cost_kind": r["cost_kind"],
            "topic": r["title"],
            "message": r["message_preview"],
        }
        for r in rows
    ]


def _daily(db, now: datetime, tz: str) -> list[dict]:
    z = ZoneInfo(tz)
    loc = now.astimezone(z)
    first = datetime(loc.year, loc.month, loc.day, tzinfo=z) - timedelta(days=CHART_DAYS - 1)
    days = {(first + timedelta(days=i)).date().isoformat(): [0.0, 0.0] for i in range(CHART_DAYS)}
    rows = db.query(
        "SELECT ts, cost_kind, cost_usd FROM llm_call WHERE ts >= ? AND cost_usd IS NOT NULL",
        (iso(first.astimezone(UTC)),),
    )
    for r in rows:
        try:
            d = parse_iso(r["ts"]).astimezone(z).date().isoformat()
        except ValueError:
            continue
        if d in days:
            days[d][0 if r["cost_kind"] == "real" else 1] += r["cost_usd"] or 0.0
    return [{"day": d, "real_usd": round(v[0], 4), "notional_usd": round(v[1], 4)} for d, v in days.items()]


def data(db, now: datetime | None = None) -> dict:
    """Every number the page shows (also `GET /usage/data.json`)."""
    now = now or db.clock()
    st = B.status(db, now)
    tz = st.tz
    wins = _windows(now, tz)
    mstart, mend = wins["month"]
    spent, credit = st.spent_usd, st.credit_usd
    return {
        "generated_at": iso(now),
        "tz": tz,
        "budget": st.to_dict(),
        "credits": {
            "credit_usd": credit,
            "used_usd": round(min(spent, credit), 4),
            "remaining_usd": round(max(credit - spent, 0.0), 4),
            "out_of_pocket_usd": round(max(spent - credit, 0.0), 4),
        },
        "windows": {k: _by_path_model(db, a, b) for k, (a, b) in wins.items()},
        "cache_hit_fast_month": _cache_hit(db, mstart, mend),
        "latency_7d": _latency(db, now - timedelta(days=LATENCY_DAYS)),
        "top_month": _top(db, mstart, mend),
        "daily": _daily(db, now, tz),
        "console": {"usage": CONSOLE_USAGE_URL, "cost": CONSOLE_COST_URL},
    }


# ---- HTML -----------------------------------------------------------------------------------------

_e = html.escape


def _usd(v: float | None) -> str:
    if v is None:
        return "-"
    return f"${v:,.2f}" if v >= 1 or v == 0 else f"${v:.3f}"


def _ms(v: int | None) -> str:
    return "-" if v is None else (f"{v / 1000:.1f} s" if v >= 1000 else f"{v} ms")


def _bar_chart(points: list[dict], key: str, label: str, color_var: str) -> str:
    """One inline SVG bar chart (30 days). Each series gets its own scale (real API money is tiny
    next to notional subscription numbers; they are never added)."""
    w, h, pad = 600, 140, 24
    vals = [p[key] for p in points]
    top = max(vals) if vals and max(vals) > 0 else 1.0
    bw = (w - pad) / max(len(points), 1)
    bars = []
    for i, (p, v) in enumerate(zip(points, vals, strict=True)):
        bh = (h - pad) * v / top
        x = pad + i * bw
        bars.append(
            f'<rect x="{x + 1:.1f}" y="{h - pad - bh:.1f}" width="{max(bw - 2, 1):.1f}" height="{bh:.1f}" '
            f'fill="var({color_var})"><title>{_e(p["day"])}: {_e(_usd(v))}</title></rect>'
        )
    first, last = (points[0]["day"][5:], points[-1]["day"][5:]) if points else ("", "")
    return (
        f"<figure><figcaption>{_e(label)} - max/day {_e(_usd(top if max(vals or [0]) > 0 else 0))}"
        f'</figcaption><svg viewBox="0 0 {w} {h}" role="img" aria-label="{_e(label)}">'
        f'<line x1="{pad}" y1="{h - pad}" x2="{w}" y2="{h - pad}" stroke="var(--line)"/>'
        + "".join(bars)
        + f'<text x="{pad}" y="{h - 6}" class="ax">{_e(first)}</text>'
        f'<text x="{w}" y="{h - 6}" class="ax" text-anchor="end">{_e(last)}</text></svg></figure>'
    )


def _budget_bar(b: dict) -> str:
    budget = b["budget_usd"] or 0
    span = max(budget, b["projected_usd"], b["spent_usd"], 1e-9) * 1.05
    pct = lambda v: min(100.0, 100.0 * v / span)  # noqa: E731
    lines = ""
    if budget > 0:
        lines = (
            f'<div class="mark warn" style="left:{pct(0.8 * budget):.1f}%" title="80%"></div>'
            f'<div class="mark over" style="left:{pct(budget):.1f}%" title="100%"></div>'
        )
    return (
        f'<div class="bbar"><div class="fill {b["level"]}" style="width:{pct(b["spent_usd"]):.1f}%"></div>'
        f'<div class="proj" style="left:{pct(b["projected_usd"]):.1f}%" title="projected"></div>{lines}</div>'
    )


def _table(rows: list[dict]) -> str:
    if not rows:
        return '<p class="muted">No calls.</p>'
    body = "".join(
        f"<tr><td>{_e(r['path'])}</td><td>{_e(r['model'])}</td><td class=n>{r['calls']}</td>"
        f"<td class=n>{_e(_usd(r['real_usd']))}</td><td class=n>{_e(_usd(r['notional_usd']))}</td></tr>"
        for r in rows
    )
    tr = sum(r["real_usd"] for r in rows)
    tn = sum(r["notional_usd"] for r in rows)
    tc = sum(r["calls"] for r in rows)
    return (
        "<div class=scroll><table><thead><tr><th>Path</th><th>Model</th><th class=n>Calls</th>"
        "<th class=n>Real (API)</th><th class=n>Notional (subscription)</th></tr></thead>"
        f"<tbody>{body}</tbody><tfoot><tr><td colspan=2>Total</td><td class=n>{tc}</td>"
        f"<td class=n>{_e(_usd(tr))}</td><td class=n>{_e(_usd(tn))}</td></tr></tfoot></table></div>"
    )


CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a64;--card:#fff;--line:#dedbd2;--real:#2563eb;
--notional:#9a8f7a;--ok:#16a34a;--warn:#d97706;--over:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--fg:#ecebe6;--muted:#a3a29b;--card:#1f1f1d;
--line:#3a3935;--real:#60a5fa;--notional:#b5ab95;--ok:#4ade80;--warn:#fbbf24;--over:#f87171}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:760px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 2px}
h2{font-size:15px;margin:0 0 8px}.muted,.ax{color:var(--muted);fill:var(--muted);font-size:12px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin:12px 0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}
.kpi b{display:block;font-size:20px}.kpi span{color:var(--muted);font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:5px 6px;border-bottom:1px solid var(--line);
text-align:left;white-space:nowrap}.n{text-align:right;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}svg{width:100%;height:auto;display:block}figure{margin:6px 0 12px}
figcaption{font-size:12px;color:var(--muted)}
.bbar{position:relative;height:14px;background:var(--line);border-radius:7px;margin:10px 0 4px}
.fill{height:100%;border-radius:7px;background:var(--ok)}.fill.warn{background:var(--warn)}
.fill.over{background:var(--over)}.mark{position:absolute;top:-4px;bottom:-4px;width:2px}
.mark.warn{background:var(--warn)}.mark.over{background:var(--over)}
.proj{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--fg);opacity:.45}
a{color:var(--real)}td.msg{white-space:normal;min-width:160px}
"""


def render(d: dict) -> str:
    b, c = d["budget"], d["credits"]
    level_word = {"ok": "under 80%", "warn": "over 80%", "over": "reached: fast path paused"}[b["level"]]
    month_tbl = _table(d["windows"]["month"])
    ch = d["cache_hit_fast_month"]
    lat = d["latency_7d"]
    top_rows = (
        "".join(
            f"<tr><td>{_e(r['ts'][5:16].replace('T', ' '))}Z</td><td>{_e(r['path'])}</td><td>{_e(r['model'] or '-')}</td>"
            f"<td class=n>{_e(_usd(r['cost_usd']))} {_e(r['cost_kind'][0])}</td><td>{_e(r['topic'] or '-')}</td>"
            f"<td class=msg>{_e(r['message'] or '')}</td></tr>"
            for r in d["top_month"]
        )
        or '<tr><td colspan=6 class="muted">Nothing yet.</td></tr>'
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Harbor Usage</title>
<style>{CSS}</style></head><body><main>
<h1>Agent Harbor usage</h1>
<p class="muted">{_e(b["month"])} in {_e(d["tz"])}. Updated {_e(d["generated_at"][:16].replace("T", " "))}Z.
Real = billed per token on the API key (fast path). Notional = what Claude Code reports for
subscription runs; no money changes hands. They are never added together.</p>

<section><h2>API budget (fast path)</h2>
<div class="kpis">
<div class="kpi"><b>{_e(_usd(b["spent_usd"]))}</b><span>spent this month of {_e(_usd(b["budget_usd"]))}</span></div>
<div class="kpi"><b>{_e(_usd(b["projected_usd"]))}</b><span>projected month end</span></div>
<div class="kpi"><b>{_e(level_word)}</b><span>80%: one Pushover; 100%: chat uses the CLI path</span></div>
</div>{_budget_bar(b)}
<p class="muted">Change it in Telegram: /settings set budget.api_monthly_usd &lt;usd&gt;. This guard
caps only what the bot spends; set a limit in the Anthropic Console too.</p></section>

<section><h2>Credits</h2><div class="kpis">
<div class="kpi"><b>{_e(_usd(c["used_usd"]))}</b><span>credit used of {_e(_usd(c["credit_usd"]))}</span></div>
<div class="kpi"><b>{_e(_usd(c["remaining_usd"]))}</b><span>remaining this month</span></div>
<div class="kpi"><b>{_e(_usd(c["out_of_pocket_usd"]))}</b><span>beyond the credit (out of pocket)</span></div>
</div><p class="muted">Ledger estimate. The Console's balance is the billing truth:
<a href="{CONSOLE_USAGE_URL}" rel="noopener">usage</a> ·
<a href="{CONSOLE_COST_URL}" rel="noopener">cost</a>. The Console also counts the other apps on the shared key.</p></section>

<section><h2>Last {CHART_DAYS} days</h2>
{_bar_chart(d["daily"], "real_usd", "Real (API) per day", "--real")}
{_bar_chart(d["daily"], "notional_usd", "Notional (subscription) per day", "--notional")}</section>

<section><h2>Today</h2>{_table(d["windows"]["today"])}</section>
<section><h2>This week</h2>{_table(d["windows"]["week"])}</section>
<section><h2>This month</h2>{month_tbl}</section>

<section><h2>Fast path quality</h2><div class="kpis">
<div class="kpi"><b>{"-" if ch["rate"] is None else f"{ch['rate'] * 100:.0f}%"}</b><span>cache hit rate (month)</span></div>
<div class="kpi"><b>{_e(_ms(lat["fast_ttft"]["p50_ms"]))} / {_e(_ms(lat["fast_ttft"]["p90_ms"]))}</b><span>fast first token p50/p90 (7 d)</span></div>
<div class="kpi"><b>{_e(_ms(lat["fast"]["p50_ms"]))} / {_e(_ms(lat["fast"]["p90_ms"]))}</b><span>fast call p50/p90 (n={lat["fast"]["n"]})</span></div>
<div class="kpi"><b>{_e(_ms(lat["chat_cli"]["p50_ms"]))} / {_e(_ms(lat["chat_cli"]["p90_ms"]))}</b><span>CLI chat run p50/p90 (n={lat["chat_cli"]["n"]})</span></div>
</div></section>

<section><h2>Top {TOP_N} costly chat calls this month</h2><div class=scroll><table>
<thead><tr><th>When</th><th>Path</th><th>Model</th><th class=n>Cost</th><th>Topic</th><th>Message</th></tr></thead>
<tbody>{top_rows}</tbody></table></div><p class="muted">r = real, n = notional.
<a href="usage/data.json">data.json</a></p></section>
</main></body></html>"""


# ---- app ------------------------------------------------------------------------------------------


def expected_login(env=None) -> str | None:
    env = os.environ if env is None else env
    v = (env.get("HARBOR_USAGE_TAILNET_LOGIN") or env.get("HARBOR_BROWSER_TAILNET_LOGIN") or "").strip()
    return v or None


def allowed(headers, expected: str | None) -> bool:
    login = (headers.get("tailscale-user-login") or "").strip()
    if not login:
        return False
    return expected is None or hmac.compare_digest(login.encode(), expected.encode())


def create_app(db, *, expected: str | None = None, switch=None) -> FastAPI:
    """`switch()` -> bool (default: the awareness switch `usage_page`)."""
    if switch is None:
        from agent_harbor.awareness import switches

        def switch() -> bool:
            return switches.enabled(SWITCH)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    secure = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'",
    }

    @app.middleware("http")
    async def gate(request: Request, call_next):
        if not switch():
            return Response("not found", status_code=404, media_type="text/plain")
        if not allowed(request.headers, expected):
            return Response("forbidden: tailnet login required", status_code=403, media_type="text/plain")
        resp = await call_next(request)
        resp.headers.update(secure)
        return resp

    @app.get("/usage")
    @app.get("/usage/")
    async def page() -> HTMLResponse:
        try:
            return HTMLResponse(render(data(db)))
        except Exception:  # noqa: BLE001
            log.exception("usage page failed")
            return HTMLResponse("usage page error (see coordinator.log)", status_code=500)

    @app.get("/usage/data.json")
    async def data_json() -> JSONResponse:
        try:
            return JSONResponse(data(db))
        except Exception:  # noqa: BLE001
            log.exception("usage data failed")
            return JSONResponse({"error": "unavailable"}, status_code=500)

    return app
