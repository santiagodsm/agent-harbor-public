"""`python -m agent_harbor.worker.mac_upsert_cli cal|rem create ...`: the chat tools' create as an
upsert (task 0132 WP3; moved here from agent_harbor.mac_upsert at integration 0138 because
mac_upsert is also imported by the coordinator side (calendar_dedup) and this entry point needs
the worker's HarborMac helper; Rule 1 test: the coordinator side never imports the worker)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from agent_harbor.mac_upsert import parse_argv, upsert_event, upsert_reminder


def main(argv: list[str] | None = None) -> int:
    """`python -m agent_harbor.mac_upsert cal|rem create ...`: the chat tools' create, as an upsert.
    Prints one JSON line (the helper's shape plus "upsert", "owner" and a plain "message" the model
    repeats: "already on your calendar, updated") and exits with the helper's code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0] not in ("cal", "rem") or argv[1] != "create":
        print(json.dumps({"ok": False, "error": "usage", "message": "cal|rem create ..."}))
        return 2
    from agent_harbor.worker.engine_email import HarborMac

    try:
        params = parse_argv(argv[2:])
    except (ValueError, OSError) as e:
        print(json.dumps({"ok": False, "error": "usage", "message": str(e)[:200]}))
        return 2
    key = params.pop("key", None)
    helper = HarborMac(
        Path(os.environ.get("HOME", str(Path.home()))) / "agent-harbor" / "libexec" / "harbor-mac"
    )
    from agent_harbor.engine import executor as X

    if not X.upsert_on():  # the switch off: the old plain create
        res = helper.call(argv[0], "create", params)
        print(json.dumps(res.data, ensure_ascii=False, sort_keys=True))
        return res.code
    if argv[0] == "cal":
        out = upsert_event(helper, params, key=key)
    else:
        out = upsert_reminder(helper, params, key=key)
    print(json.dumps(out.as_json(), ensure_ascii=False, sort_keys=True))
    return 0 if out.ok else (out.code or 1)


if __name__ == "__main__":  # pragma: no cover - the wrappers' entry point
    sys.exit(main())
