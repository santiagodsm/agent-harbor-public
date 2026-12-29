"""Shared fixtures for the harbor-files tests: temp app home and a temp 'HomeData' mount.

Never touches /Volumes/HomeData: the mount is a temp dir and the UUID guard is a stub (or the real
guard pointed at the temp dir, which must fail because it is not the expected volume).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from agent_harbor.files import callers, spool
from agent_harbor.files.homedata import HomeData
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.service import FilesService
from agent_harbor.files.settings import FilesConfig
from agent_harbor.files.store import FilesDB

TOKENS = {"tok-pilot": "p" * 40, "tok-family": "f" * 40}

# W18: a stand-in for the `age` binary (age is not installed on the build Mac; real-crypto tests
# are `live`). Same command line as age; "encryption" is a byte XOR under the real age header, and
# decryption only works with the identity that matches a recipient, like age. Never real crypto.
FAKE_RECIPIENT = "age1" + "q" * 58
FAKE_IDENTITY = "AGE-SECRET-KEY-1" + "Q" * 58
WRONG_IDENTITY = "AGE-SECRET-KEY-1" + "P" * 58
FAKE_AGE = r"""#!{python}
import sys
args = sys.argv[1:]
mode, recips, ident, out, inp = None, [], None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a in ("-e", "-d"):
        mode = a
    elif a == "-r":
        i += 1; recips.append(args[i])
    elif a == "-i":
        i += 1; ident = args[i]
    elif a == "-o":
        i += 1; out = args[i]
    else:
        inp = a
    i += 1
data = open(inp, "rb").read() if inp else sys.stdin.buffer.read()
H = b"age-encryption.org/v1\n"
if mode == "-e":
    res = H + b"-> fake " + ",".join(recips).encode() + b"\n---\n" + bytes(b ^ 0x5A for b in data)
else:
    key = open(ident).read().strip()
    want = "age1" + key[len("AGE-SECRET-KEY-1"):].lower()
    if not data.startswith(H):
        sys.stderr.write("age: error: not an age file\n"); sys.exit(1)
    head, _, body = data[len(H):].partition(b"\n---\n")
    if want.encode() not in head[len(b"-> fake "):].split(b","):
        sys.stderr.write("age: error: no identity matched any of the recipients\n"); sys.exit(1)
    res = bytes(b ^ 0x5A for b in body)
if out:
    open(out, "wb").write(res)
else:
    sys.stdout.buffer.write(res)
"""


def install_fake_age(d: Path, recipients: bool = True) -> tuple[Path, Path]:
    """(fake age binary, recipients file). `recipients=False`: the key is not set up yet."""
    d.mkdir(parents=True, exist_ok=True)
    binary = d / "age"
    binary.write_text(FAKE_AGE.replace("{python}", sys.executable))
    os.chmod(binary, 0o755)
    rec = d / "files-age-recipients.txt"
    if recipients:
        rec.write_text(f"# test key\n{FAKE_RECIPIENT}\n")
        os.chmod(rec, 0o600)
    return binary, rec


class Keychain:
    """Stub Keychain reader for the age identity: None = item missing."""

    def __init__(self, value: str | None = FAKE_IDENTITY):
        self.value = value
        self.calls: list[str] = []

    def __call__(self, item: str, timeout: float):
        self.calls.append(item)
        return self.value


class Guard:
    """Stub UUID guard: passes unless `fail` is set (then raises like volume_guard)."""

    def __init__(self):
        self.fail: Exception | None = None
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.fail is not None:
            raise self.fail


class Env:
    def __init__(
        self,
        tmp: Path,
        rules=None,
        lanes: bool = False,
        age_key: bool = True,
        auto_file: bool = True,
        audio: bool = False,
    ):
        self.tmp = tmp
        # W9: the PDF/image lanes run in the service tick; core tests keep them off so they test
        # the front and exit alone (and never run a real pdftotext). tests/test_files_lanes.py: on.
        self.lanes = lanes
        self.audio = audio  # W17: the audio lane (tests/test_audio_lane.py, test_voice_notes.py)
        self.home = tmp / "home"
        self.mount = tmp / "mount"
        self.mount.mkdir(parents=True)
        # W18: encryption works by default (fake age + test public key); age_key=False = not set up
        self.age_bin, self.age_recipients = install_fake_age(tmp / "agebin", recipients=age_key)
        self.keychain = Keychain()
        self.cfg = FilesConfig(
            home=self.home,
            homedata_mount=self.mount,
            homedata_uuid="TEST-UUID",
            age_bin=self.age_bin,
            age_recipients=self.age_recipients,
            auto_file=auto_file,
        )
        for d in (self.cfg.spool_in, self.cfg.spool_out, self.cfg.tmp_dir, self.cfg.data_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.guard = Guard()
        self.rules = rules
        self.open()
        callers.register(self.db, "pilot", "tok-pilot", ["personal", "project:*"], "personal")
        callers.register(self.db, "family", "tok-family", ["family/shared"], "family/shared")
        self.n = 0

    def open(self) -> None:
        """(Re)open everything, as a service restart would."""
        self.db = FilesDB(self.cfg.db_path)
        self.db.migrate()
        self.hd = HomeData(self.mount, "TEST-UUID", timeout_s=2.0, guard=self.guard, guard_ttl_s=0)
        kw = {"rules": self.rules} if self.rules is not None else {}
        self.p = Pipeline(cfg=self.cfg, db=self.db, homedata=self.hd, **kw)
        self.p.age.keychain = self.keychain
        self.svc = FilesService(self.p)
        if not self.lanes:
            self.svc.lanes.tick = lambda: {}
        if not self.audio:
            self.svc.audio.tick = lambda: {}

    def restart(self) -> None:
        self.db.close()
        self.open()

    def drop(
        self,
        content: bytes,
        *,
        caller="pilot",
        hid=None,
        scope=None,
        name="Factura.pdf",
        caption=None,
        trusted: bool = False,
    ) -> Path:
        """A caller's hand-off: payload in <home>/tmp, JSON in its spool dir."""
        self.n += 1
        hid = hid or f"h{self.n}"
        payload = self.cfg.tmp_dir / f"{caller}-{hid}.bin"
        payload.write_bytes(content)
        data = {
            "v": 1,
            "id": hid,
            "caller": caller,
            "file": str(payload),
            "source": {"original_name": name, "chat_id": "1", "message_id": str(self.n)},
        }
        if scope:
            data["scope"] = scope
        if caption:
            data["source"]["caption"] = caption
        if trusted:  # the owner's own Telegram upload (files/lanes/policy.is_trusted)
            from agent_harbor.config import AUTHORIZED_USER_ID

            data["source"].update(channel="telegram", sender_id=str(AUTHORIZED_USER_ID))
        return spool.write_handoff(self.cfg.spool_in, data)

    def events(self, caller="pilot") -> list[dict]:
        d = self.cfg.spool_out / caller
        if not d.is_dir():
            return []
        return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))]

    def kinds(self, caller="pilot") -> list[str]:
        return sorted(e["kind"] for e in self.events(caller))

    def mount_files(self) -> list[str]:
        return sorted(str(p.relative_to(self.mount)) for p in self.mount.rglob("*") if p.is_file())
