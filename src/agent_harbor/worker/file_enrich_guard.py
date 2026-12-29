"""Claude Code PreToolUse hook of the restricted file_enrich session (Q11, PA 5.1). Fail closed.

It allows exactly two things: the Read tool on the one staged file given with `--allow` (compared
after resolving symlinks and `..`), and `StructuredOutput`, the tool Claude Code itself adds for
`--json-schema` to hand back the verdict (task 0059: on 2.1.311 the verdict arrives only through
it; it has no side effect, its input is the verdict, which is validated afterwards like any model
text). Every other call (any other tool, MCP tools, another path, unreadable hook input) exits 2:
Claude Code blocks the call and shows the stderr line to the model. Without `--allow` (text mode:
the text is already in the prompt) only StructuredOutput is allowed.

Second layer only: the session is also started with `--tools Read`, deny rules for the other
tools, `--strict-mcp-config` without servers and an otherwise empty working directory
(worker/runner_file_enrich.py). Standard library only, Python 3.9-compatible; invoked as
`<python> -I <this file> [--allow <path>]`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

# Claude Code's built-in tool for --json-schema output (exact name; "mcp__..." never matches)
STRUCTURED_OUTPUT = "StructuredOutput"


def allowed(event: object, allow: str | None) -> bool:
    if not isinstance(event, dict):
        return False
    if event.get("tool_name") == STRUCTURED_OUTPUT:
        return isinstance(event.get("tool_input"), dict)
    if not allow:
        return False
    if event.get("tool_name") != "Read":
        return False
    ti = event.get("tool_input")
    fp = ti.get("file_path") if isinstance(ti, dict) else None
    if not isinstance(fp, str) or not fp or "\x00" in fp:
        return False
    return os.path.realpath(fp) == os.path.realpath(allow)


def main(argv=None, stdin=None) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--allow", default=None)
    try:
        args, _ = ap.parse_known_args(argv)
    except SystemExit:
        print("blocked: bad hook arguments", file=sys.stderr)
        return 2
    try:
        event = json.load(stdin if stdin is not None else sys.stdin)
    except (ValueError, OSError):
        print("blocked: unreadable hook input", file=sys.stderr)
        return 2
    if allowed(event, args.allow):
        return 0
    what = args.allow or "nothing"
    print(
        f"blocked: this session may only use Read on {what}; return the verdict with {STRUCTURED_OUTPUT}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
