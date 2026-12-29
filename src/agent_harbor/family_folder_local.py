"""Family Folder bridge, backend `mini_drive` (task 0140 WP9, Owner's decision 2026-11-15): the
mini worker reads and writes the folder through Drive for desktop at
`~/Library/CloudStorage/GoogleDrive-owner@example.com/My Drive/Family Folder` (folder set
"Available offline"; the venv's real python has Full Disk Access). Worker side only: never imported
by the coordinator's code paths that run on its loop (CLAUDE.md Rule 1 and "HomeData access never
blocks" applied to File Provider paths).

Safety, because a File Provider path can hang or refuse:
- Every file operation runs in a CHILD PROCESS (`python -I -c HELPER`, the same interpreter, so the
  same Full Disk Access grant) with a hard timeout (TIMEOUT_S). On timeout the child is killed and
  abandoned (never waited on without a limit), so a stuck File Provider call can never block the
  worker. No model, no network.
- `EDEADLK` (errno 11, "Resource deadlock avoided") = a dataless file that a background process
  cannot materialise = the folder is not available offline. Reported as `not_offline`; no write.
- `fda_check()`: the venv's real python must be the binary Owner granted Full Disk Access
  (GRANTED_PYTHON, or HARBOR_FAMILY_FOLDER_PYTHON); a uv upgrade changes the path and silently loses
  the grant, so a mismatch is reported (`fda_changed`) and nothing is read or written.

Writes (`write_file`): the child re-reads the file, refuses when its sha256 is not the planned base
(the caller re-plans from a fresh read), overwrites it IN PLACE (task 0141: never temp + rename, which
left "name (1).md" copies in the TEST folder), fsyncs, reads back and compares bytes, and checks that
Drive's item id (xattr com.google.drivefs.item-id#S) is the same before and after.
Tests replace CHILD (the process runner).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_harbor.personal import SETTINGS

REAL_DIR = f"~/Library/CloudStorage/GoogleDrive-{SETTINGS.mail_personal}/My Drive/Family Folder"
TEST_DIR = f"~/Library/CloudStorage/GoogleDrive-{SETTINGS.mail_personal}/My Drive/Family Folder TEST (Harbor)"
# the binary that has Full Disk Access on the mini (verified 2026-11-15)
GRANTED_PYTHON = "~/.local/share/uv/python/cpython-3.12.12-macos-aarch64-none/bin/python3.12"
TIMEOUT_S = 20.0
MAX_BYTES = 1_000_000
NAMES = ("README.md", "owner-notes.md", "andrea-notes.md", "family-shared.md", "ARCHIVE.md")

# The child: one JSON request on stdin, one JSON answer on stdout. Standard library only.
HELPER = r"""
import base64, errno, hashlib, json, os, sys
req = json.loads(sys.stdin.read())
root, op = req["root"], req["op"]
def err(e):
    return {"ok": False, "errno": getattr(e, "errno", None), "error": repr(e)[:300]}
def safe(name):
    if name not in ("README.md", "owner-notes.md", "andrea-notes.md", "family-shared.md", "ARCHIVE.md"):
        raise ValueError("unexpected file name")
    return os.path.join(root, name)
def dupes():
    # "<name> (1).md" next to a real name: Drive for desktop kept two copies; never guess which is real
    import re
    out = []
    for n in os.listdir(root):
        m = re.fullmatch(r"(.+?) \(\d+\)(\.md)", n)
        if m and (m.group(1) + m.group(2)) in NAMES:
            out.append(n)
    return sorted(out)
NAMES = ("README.md", "owner-notes.md", "andrea-notes.md", "family-shared.md", "ARCHIVE.md")
try:
    d = dupes()
    if d:
        print(json.dumps({"ok": False, "duplicate": d}))
        sys.exit(0)
    if op == "stat":
        out = {}
        for n in req["names"]:
            st = os.stat(safe(n))
            out[n] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        print(json.dumps({"ok": True, "files": out}))
    elif op == "read":
        out = {}
        for n in req["names"]:
            with open(safe(n), "rb") as f:
                b = f.read(%(max)d + 1)
            if len(b) > %(max)d:
                raise ValueError("file too big")
            out[n] = {"b64": base64.b64encode(b).decode(), "sha256": hashlib.sha256(b).hexdigest()}
        print(json.dumps({"ok": True, "files": out}))
    elif op == "write":
        p = safe(req["name"])
        new = base64.b64decode(req["b64"])
        with open(p, "rb") as f:
            cur = f.read()
        if hashlib.sha256(cur).hexdigest() != req["base_sha256"]:
            cur_sha = hashlib.sha256(cur).hexdigest()
            print(json.dumps({"ok": False, "conflict": True, "current_sha256": cur_sha}))
            sys.exit(0)
        # task 0141: overwrite IN PLACE (same inode), never temp + rename: a rename in a Drive for
        # desktop folder can make Drive keep two copies ("name (1).md"). Drive's item id (xattr)
        # must be the same before and after.
        def item_id(path):
            import subprocess
            try:
                r = subprocess.run(["/usr/bin/xattr", "-p", "com.google.drivefs.item-id#S", path],
                                   capture_output=True, text=True, timeout=5)
            except Exception:
                return None
            return r.stdout.strip() if r.returncode == 0 else None
        before_id = item_id(p)
        method = "overwrite"
        with open(p, "r+b") as f:
            f.seek(0); f.write(new); f.truncate(); f.flush(); os.fsync(f.fileno())
        with open(p, "rb") as f:
            back = f.read()
        after_id = item_id(p)
        # an id that was there must still be the same one; a file without the attribute is reported
        # (item_id_same None) and checked against Drive's listing by the confirm step
        same = None if before_id is None else (before_id == after_id)
        print(json.dumps({"ok": back == new and same is not False, "method": method,
                          "sha256": hashlib.sha256(back).hexdigest(), "size": len(back),
                          "verify": back == new, "item_id": after_id, "item_id_same": same}))
    else:
        print(json.dumps({"ok": False, "error": "unknown op"}))
except Exception as e:
    print(json.dumps(err(e)))
""" % {"max": MAX_BYTES}


class LocalError(RuntimeError):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind  # not_offline | timeout | fda_changed | io | conflict | verify


def root(mode: str) -> str:
    return os.path.expanduser(TEST_DIR if mode == "test" else REAL_DIR)


def granted_python() -> str:
    return os.path.realpath(
        os.path.expanduser(os.environ.get("HARBOR_FAMILY_FOLDER_PYTHON") or GRANTED_PYTHON)
    )


def fda_check(executable: str | None = None) -> tuple[bool, str]:
    """(ok, real path): the interpreter running file ops is the one with the Full Disk Access grant."""
    real = os.path.realpath(executable or sys.executable)
    return real == granted_python(), real


def _run_child(req: dict, timeout_s: float = TIMEOUT_S) -> dict:
    """Run HELPER in a child process with a hard timeout. A child that does not die after kill is
    abandoned (at most 2 s more), never waited on forever."""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", HELPER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
        env={"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8"},
    )
    try:
        out, _ = proc.communicate(json.dumps(req), timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass  # stuck in the kernel: abandoned
        raise LocalError("timeout", f"no answer in {timeout_s:.0f} s") from None
    try:
        return json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise LocalError("io", "child gave no answer") from None


CHILD = _run_child


def _call(req: dict) -> dict:
    ok, real = fda_check()
    if not ok:
        raise LocalError(
            "fda_changed", f"python is {real}, Full Disk Access was granted to {granted_python()}"
        )
    ans = CHILD(req)
    if ans.get("ok") or ans.get("conflict"):
        return ans
    if ans.get("duplicate"):
        raise LocalError("duplicate", ", ".join(ans["duplicate"])[:200])
    if ans.get("errno") == 11:
        raise LocalError("not_offline", "the folder is not available offline on the mini (EDEADLK)")
    if ans.get("verify") is False:
        raise LocalError("verify", "read-back differs from what was written")
    raise LocalError("io", str(ans.get("error") or "file operation failed")[:200])


def stat(mode: str, names=NAMES) -> dict:
    """{name: {"size", "mtime_ns"}}. Cheap: no model, no read."""
    return _call({"op": "stat", "root": root(mode), "names": list(names)})["files"]


def read(mode: str, names=NAMES) -> dict:
    """{name: {"text", "sha256"}}, exact bytes (UTF-8)."""
    files = _call({"op": "read", "root": root(mode), "names": list(names)})["files"]
    return {
        n: {"text": base64.b64decode(f["b64"]).decode("utf-8"), "sha256": f["sha256"]}
        for n, f in files.items()
    }


def write_file(mode: str, name: str, base_sha256: str, text: str) -> dict:
    """Write `text` only if the file is still `base_sha256`. Returns {"sha256", "size", "method"};
    raises LocalError("conflict") when the file moved (the caller re-reads and re-plans)."""
    t0 = time.monotonic()
    ans = _call(
        {
            "op": "write",
            "root": root(mode),
            "name": name,
            "base_sha256": base_sha256,
            "b64": base64.b64encode(text.encode("utf-8")).decode(),
        }
    )
    if ans.get("conflict"):
        raise LocalError("conflict", "the file changed since it was read")
    return {
        "sha256": ans["sha256"],
        "size": ans["size"],
        "method": ans["method"],
        "item_id_same": ans.get("item_id_same"),
        "s": round(time.monotonic() - t0, 2),
    }


def describe(e: LocalError) -> str:
    return {
        "not_offline": "Family Folder not available offline on the mini",
        "timeout": "Family Folder did not answer on the mini (file access timed out)",
        "fda_changed": "Family Folder: the mini's Python changed and lost Full Disk Access",
        "duplicate": "Family Folder has duplicate copies on the mini (like 'name (1).md'); not writing",
    }.get(e.kind, f"Family Folder file access failed on the mini ({e.kind})")


def known_path(p: str) -> Path:
    return Path(os.path.expanduser(p))
