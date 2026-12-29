"""Fast-path smoke (task 0135 WP6): one real turn through FastPath with a dry sink and no catalog tools.

    python -m agent_harbor.worker.fast_smoke [--hard] "hola"

Must run in the gui session (a LaunchAgent job: the Keychain item is not readable over SSH). Prints
one JSON line: first-text and total times, the model that answered, the usage rows (what the ledger
would get) and the first 80 characters of the reply. Never prints the key. Costs well under $0.01
for a short message on Sonnet (no catalog tools; the control tools and web search are offered but
a greeting uses none).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from agent_harbor.worker import fast_path, fast_tools


class _TimingSink:
    def __init__(self):
        self.t0 = time.monotonic()
        self.first: float | None = None

    def text(self, delta: str) -> None:
        if self.first is None and delta:
            self.first = time.monotonic() - self.t0

    def status(self, line: str) -> None:
        pass


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    hard = "--hard" in args
    args = [a for a in args if a != "--hard"]
    text = " ".join(args) or "hola"
    secrets = Path.home() / "agent-harbor" / "config" / "secrets.env"
    key = fast_path.read_api_key(secrets)
    if key is None:
        print(json.dumps({"ok": False, "error": "no key"}))
        return 2
    rows: list[dict] = []

    def record(task, new):
        rows.extend(new)
        return True

    def no_tools(cfg, task):
        return fast_tools.ToolContext(env={}, available=set())

    fp = fast_path.FastPath(fast_path.make_client(key), record=record, tool_ctx_factory=no_tools)
    task = {"task_id": 0, "kind": "chat", "prompt": text, "conversation_id": 0, "conversation_title": "smoke"}
    sink = _TimingSink()
    t0 = time.monotonic()
    res = fp.run(None, task, "mini agent Shelly", "chat_hard" if hard else "chat_fast", sink=sink)
    out = {
        "ok": res.handled,
        "reason": res.reason,
        "model": res.model,
        "first_text_ms": int(sink.first * 1000) if sink.first is not None else None,
        "total_ms": int((time.monotonic() - t0) * 1000),
        "cost_estimate_usd": round(res.cost_usd, 6),
        "calls": rows,
        "reply": (res.text or "")[:80],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if res.handled else 1


if __name__ == "__main__":
    sys.exit(main())
