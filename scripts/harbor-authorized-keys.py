#!/usr/bin/python3
"""Edit harbor's ~/.ssh/authorized_keys for WP1 (2026-10-26). Run AS harbor (Python 3.9, stdlib).

  harbor-authorized-keys.py --coordinator-merge-key "<type> <base64>" [--file F]

- adds (or replaces, matched by key blob) the coordinator merge door:
    command="/Users/harbor/bin/harbor-shell coordinator-merge",restrict,from="127.0.0.1,::1" <key>
- removes every line whose forced command is harbor-backup-serve: harbor never touches
  /Volumes/HomeData again; the MacBook pull now goes to miniowner's own forced command.
- keeps every other line (the two worker keys) unchanged; backs the file up first; writes
  atomically with mode 0600. Prints what it did, never a key body.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time

KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]{40,}$")
DOOR = 'command="/Users/harbor/bin/harbor-shell coordinator-merge",restrict,from="127.0.0.1,::1"'


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coordinator-merge-key", required=True)
    ap.add_argument("--file", default=os.path.expanduser("~/.ssh/authorized_keys"))
    a = ap.parse_args(argv)
    key = a.coordinator_merge_key.strip()
    if not KEY_RE.match(key):
        sys.exit("not a single ssh public key: expected '<type> <base64>'")
    blob = key.split()[1]
    try:
        with open(a.file, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    kept, removed = [], []
    for line in lines:
        if "harbor-backup-serve" in line:
            removed.append("backup-serve line (" + line.split()[-1] + ")")
            continue
        if blob in line.split():
            removed.append("old coordinator-merge line")
            continue
        kept.append(line)
    new = kept + ["%s %s coordinator-merge@agent-harbor" % (DOOR, key)]
    if new == lines:
        print("authorized_keys already up to date")
        return 0
    if os.path.exists(a.file):
        shutil.copy2(a.file, "%s.bak-agent-harbor-%s" % (a.file, time.strftime("%Y%m%d-%H%M%S")))
    tmp = a.file + ".tmp-agent-harbor"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(new) + "\n")
    os.replace(tmp, a.file)
    for r in removed:
        print("removed: %s" % r)
    print("added: coordinator-merge door (from 127.0.0.1/::1 only); %d other line(s) kept" % len(kept))
    return 0


if __name__ == "__main__":
    sys.exit(main())
