"""Integration 0117 (fix a): X1's helper arguments against the real harbor-mac 1.5 helper (H1).

X1 (mail_actions) builds the `--input -` object for `harbor-mac mail junk|unjunk|block|unblock|
delete`; the helper is the contract (keys = its option names). Each case runs X1's real public
function with a recording port, replays the exact call against the testing build with
HARBOR_MAC_STOP_BEFORE_FRAMEWORK (exit 9 = every pure check passed, nothing touched Mail), and
checks the helper's payload hash equals the one X1 computes. For delete the helper also checks an
approval row whose hash is X1's delete_hash: reaching the gate proves both hashes agree.
"""

from __future__ import annotations

import json
import shutil
import sys
import time

import pytest
from test_harbor_mac import approval_db, binaries, root, run  # noqa: F401 - pytest fixtures

from agent_harbor import mail_actions as MA
from agent_harbor.awareness import switches as SW

needs_swift = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None, reason="needs macOS and swiftc"
)
P_, SCOPE = "owner", "personal:owner"
ACC = "iCloud"
MID = "<c1.Concertly+x@mail.concertly.com>"
ADDR = "Updates@ConcertLy.com"


class RecordingPorts:
    """The worker port surface X1 uses here; `helper` records instead of running anything."""

    def __init__(self):
        self.calls: list[tuple[str, dict, str | None]] = []

    def helper(self, cmd, params, approval=None):
        self.calls.append((cmd, dict(params), approval))
        return 0, {"ok": True, "moved": True, "created": True, "removed": 1}

    def lookup(self, account, message_id, want_html_link=False):
        return {"account": account, "facts": {"sender": "updates@concertly.com"}}

    def contacts_has(self, address):
        return False


@pytest.fixture
def on(tmp_path, monkeypatch):
    sw = tmp_path / "awareness.json"
    sw.write_text(json.dumps({"mail_actions": True}))
    SW.set_path(sw)
    monkeypatch.setenv("HARBOR_ENGINE_CONNECTORS", str(tmp_path / "engine-connectors.json"))
    yield
    SW.set_path(None)


def _x1_call(action: str) -> tuple[str, dict, str | None]:
    ports = RecordingPorts()
    if action in ("junk", "unjunk"):
        getattr(MA, action)(None, P_, SCOPE, account=ACC, message_id=MID, ports=ports)
    elif action in ("block", "unblock"):
        getattr(MA, action)(None, P_, SCOPE, address=ADDR, ports=ports)
    else:
        MA.delete(None, P_, SCOPE, account=ACC, message_id=MID, approval="ap-1", ports=ports)
    assert len(ports.calls) == 1, ports.calls
    return ports.calls[0]


def _x1_hash(action: str) -> str:
    if action in ("block", "unblock"):
        return MA.action_hash(action, address=ADDR)
    return MA.action_hash(action, account=ACC, message_id=MID)


@needs_swift
@pytest.mark.parametrize("action", ["junk", "unjunk", "block", "unblock", "delete"])
def test_x1_arguments_are_accepted_by_the_1_5_helper_with_the_same_hash(binaries, root, on, action):  # noqa: F811
    cmd, params, approval = _x1_call(action)
    assert cmd == action
    assert set(params) <= {"message-id", "account", "address"}, params  # the helper's option names
    want = _x1_hash(action)
    # the hash the helper computes from exactly X1's input
    stdin = json.dumps({**params, "action": action})
    code, out = run(binaries["testing"], root, "mail", "action-hash", "--input", "-", stdin=stdin)
    assert code == 0, out
    assert out["payload_hash"] == want
    if action == "delete":
        assert want == MA.delete_hash(ACC, MID)
        approval_db(root, action="mail.delete", payload_hash=want, expires=time.time() + 600)
    # the real command with X1's input: every pure check passes and it stops before Mail (exit 9)
    extra = ["--approval", approval] if approval else []
    code, out = run(binaries["testing"], root, "mail", cmd, *extra, "--input", "-", stdin=json.dumps(params))
    assert code == 9 and out["error"] == "test_stop", out
    assert set(out["input_keys"]) == set(params) | ({"approval"} if approval else set())


@needs_swift
def test_the_old_shape_is_refused_by_the_helper(binaries, root):  # noqa: F811
    """What X1 sent before 0117: `message_id` and an extra `rule` key are usage errors (exit 2)."""
    code, _ = run(binaries["testing"], root, "mail", "junk", "--input", "-",
                  stdin=json.dumps({"account": ACC, "message_id": "m@x"}))
    assert code == 2
    code, _ = run(binaries["testing"], root, "mail", "block", "--input", "-",
                  stdin=json.dumps({"address": "a@b.example", "rule": "Agent Harbor block: a@b.example"}))
    assert code == 2


def test_invoker_keeps_a_json_line_with_u2028_whole(tmp_path):
    """0117 fix h: HarborMac.call splits the helper's output on "\\n" only; U+2028 / U+2029 inside
    a JSON string (an echoed subject or text body) no longer cut the answer in two."""
    from agent_harbor.worker.engine_email import HarborMac

    body = "line one\u2028line two\u2029end"
    h = tmp_path / "harbor-mac"
    out = json.dumps({"ok": True, "body": body}, ensure_ascii=False)
    (tmp_path / "out.json").write_text("noise before\n" + out + "\n", encoding="utf-8")
    h.write_text(
        "#!/bin/sh\n"
        "# <key>CFBundleShortVersionString</key><string>1.5.0</string>\n"
        f'cat > /dev/null; cat "{tmp_path / "out.json"}"\n'
    )
    h.chmod(0o755)
    assert "\u2028" in out  # raw, not escaped: the case splitlines() broke
    res = HarborMac(h).call("mail", "draft", {"subject": body})
    assert res.code == 0 and res.data == {"ok": True, "body": body}
