"""`age` encryption at rest for the file library (W18, task 0052; FP decisions 5, 6; NIGHT_PLAN Q7).

What is encrypted: every file classed sensitive, everything under `identity` and `health`, and
`finance/taxes` (`requires_encryption`). The `.meta.json` sidecar of such a file is encrypted too
(it carries the title, summary and captions). Text sidecars are never written for them.

Keys:
- Encryption needs only the PUBLIC key(s) (age "recipients"), read from a plain config file
  (`<home>/config/files-age-recipients.txt`, one `age1...` per line, `#` comments). Nothing
  secret is needed to file.
- Decryption ([Send] from /find, /reprocess of an encrypted file) needs the PRIVATE key, which
  lives only in the mini Keychain (item `agent-harbor-files-age-identity`, created with the owner,
  source in 1Password). It is read with `security find-generic-password -s <item> -w` under a
  hard timeout, so a Keychain that wants to prompt fails instead of waiting. Missing = "not
  available yet". The key is written for the one `age -d` call into a 0600 file inside a 0700
  staging dir on the internal disk and deleted right after; it is never logged.

Fail closed: no recipient file, a malformed recipient, or no `age` binary -> `CryptoUnavailable`.
The filing step then HOLDS the file in the inbox (never files it in clear) and resumes by itself
when the key appears (exit.py, service.py).

Plaintext never touches HomeData: the plaintext for `age -e` / the output of `age -d` lives only
in `<home>/staging/crypt/<file_id>-<tag>/` on the internal disk and is removed when done.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.files.settings import FilesConfig

AGE_CANDIDATES = ("/opt/homebrew/bin/age", "/usr/local/bin/age")
SECURITY = "/usr/bin/security"
AGE_HEADER = b"age-encryption.org/v1\n"
# bech32 alphabet (no 1, b, i, o); X25519 recipients and identities are 58 characters after the prefix
RECIPIENT_RE = re.compile(r"^age1[02-9ac-hj-np-z]{58}$")
IDENTITY_RE = re.compile(r"^AGE-SECRET-KEY-1[02-9AC-HJ-NP-Z]{58}$")
KEYCHAIN_ITEM_RE = re.compile(r"^[a-z][a-z0-9-]{2,80}$")
KEYCHAIN_TIMEOUT_S = 10.0
MAX_RECIPIENTS_BYTES = 16 * 1024

# FP decision 6: what is always encrypted, whatever the verdict says
ENCRYPTED_CATEGORIES = ("identity", "health")
ENCRYPTED_SUBFOLDERS = {"finance": ("taxes",)}

HOLD_REASON = "encryption_unavailable"


class CryptoUnavailable(RuntimeError):
    """Encryption cannot run now (no recipient, bad recipient file, no `age`). Hold, never clear."""


class KeyUnavailable(RuntimeError):
    """The private key is not in the Keychain (or the Keychain did not answer in time)."""


class CryptoError(RuntimeError):
    """`age` ran and failed, timed out, or wrote something that is not an age file."""


def requires_encryption(sensitivity: str | None, category: str | None, subfolder: str | None) -> bool:
    """FP decision 6. `subfolder` is the subject level right under the category (`finance/taxes`)."""
    if sensitivity == "sensitive":
        return True
    if category in ENCRYPTED_CATEGORIES:
        return True
    return bool(category and subfolder and subfolder in ENCRYPTED_SUBFOLDERS.get(category, ()))


def crypt_timeout(size: int, base_s: float = 30.0) -> float:
    """`age` on the internal disk: generous, but bounded (same scale as the HomeData copies)."""
    return base_s + size / (20 * 1024 * 1024)


Runner = Callable[..., subprocess.CompletedProcess]
KeychainReader = Callable[[str, float], "str | None"]


def keychain_secret(item: str, timeout: float = KEYCHAIN_TIMEOUT_S) -> str | None:
    """The item's password, or None (missing, refused, or no answer within `timeout`). Never logged.
    A Keychain that would show a prompt does not answer in time and is killed: no waiting."""
    if not KEYCHAIN_ITEM_RE.match(item or ""):
        return None
    try:
        proc = subprocess.run(
            [SECURITY, "find-generic-password", "-s", item, "-w"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = proc.stdout.strip() if proc.returncode == 0 else ""
    return out or None


@dataclass
class Age:
    recipients_file: Path
    identity_item: str
    age_bin: Path | None = None
    runner: Runner = subprocess.run
    keychain: KeychainReader = keychain_secret

    @classmethod
    def from_config(cls, cfg: FilesConfig) -> Age:
        return cls(cfg.age_recipients_path, cfg.age_identity_item, cfg.age_bin)

    # ---- availability (cheap: two stats and a small read; called every tick) -----------------

    def binary(self) -> str:
        cands = [str(self.age_bin)] if self.age_bin else list(AGE_CANDIDATES)
        for c in cands:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return c
        raise CryptoUnavailable("the age program is not installed")

    def recipients(self) -> list[str]:
        """Validated public keys. A file anyone else could write is refused (it decides who can
        read the library)."""
        p = self.recipients_file
        try:
            st = p.stat()
        except FileNotFoundError:
            raise CryptoUnavailable("the encryption key is not set up yet (no age public key)") from None
        except OSError as e:
            raise CryptoUnavailable(f"cannot read the age public key file: {e}") from e
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RECIPIENTS_BYTES:
            raise CryptoUnavailable("the age public key file is not a small regular file")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or st.st_uid != os.getuid():
            raise CryptoUnavailable("the age public key file is writable by others or not ours")
        out = []
        for line in p.read_text(encoding="ascii", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not RECIPIENT_RE.match(line):
                raise CryptoUnavailable("the age public key file has a line that is not an age1 key")
            out.append(line)
        if not out:
            raise CryptoUnavailable("the encryption key is not set up yet (no age public key)")
        return out

    def status(self) -> str | None:
        """None when encryption can run now, else the plain reason."""
        try:
            self.binary()
            self.recipients()
        except CryptoUnavailable as e:
            return str(e)
        return None

    # ---- encryption (public key only) --------------------------------------------------------

    def _args(self) -> list[str]:
        args = [self.binary(), "-e"]
        for r in self.recipients():
            args += ["-r", r]
        return args

    def _run(self, args: list[str], timeout: float, data: bytes | None = None) -> bytes:
        try:
            proc = self.runner(
                args,
                input=data,
                stdin=None if data is not None else subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={"PATH": "/usr/bin:/bin"},
            )
        except subprocess.TimeoutExpired as e:
            raise CryptoError(f"age did not finish within {timeout:.0f} s") from e
        except OSError as e:
            raise CryptoError(f"could not run age: {e}") from e
        if proc.returncode != 0:
            # age's stderr never contains key material (it names files and errors only)
            err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise CryptoError(f"age failed: {(err[-1] if err else 'exit ' + str(proc.returncode))[:200]}")
        return proc.stdout or b""

    def encrypt_file(self, src: Path, dest: Path, size: int) -> None:
        """Internal disk -> internal disk. `dest` is checked to be an age file."""
        dest.unlink(missing_ok=True)
        self._run([*self._args(), "-o", str(dest), str(src)], crypt_timeout(size))
        with open(dest, "rb") as f:
            if f.read(len(AGE_HEADER)) != AGE_HEADER:
                dest.unlink(missing_ok=True)
                raise CryptoError("age wrote something that is not an age file")

    def encrypt_bytes(self, data: bytes) -> bytes:
        """Small payloads (the .meta.json sidecar) through stdin/stdout: no plaintext file at all."""
        out = self._run(self._args(), crypt_timeout(len(data)), data=data)
        if not out.startswith(AGE_HEADER):
            raise CryptoError("age wrote something that is not an age file")
        return out

    # ---- decryption (private key from the Keychain) -------------------------------------------

    def identity(self) -> str:
        key = self.keychain(self.identity_item, KEYCHAIN_TIMEOUT_S)
        if not key:
            raise KeyUnavailable("the decryption key is not available yet")
        key = key.strip()
        if not IDENTITY_RE.match(key):
            raise KeyUnavailable("the decryption key in the Keychain is not an age key")
        return key

    def decrypt_file(self, src: Path, dest: Path, size: int, key: str | None = None) -> None:
        """Internal disk -> internal disk. The key file lives next to `src` for the one call.
        `key`: an identity already read with `identity()` (one Keychain read per decryption)."""
        key = key or self.identity()
        binary = self.binary()
        work = src.parent
        keyfile = work / ".identity"
        dest.unlink(missing_ok=True)
        fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(key + "\n")
            del key
            self._run([binary, "-d", "-i", str(keyfile), "-o", str(dest), str(src)], crypt_timeout(size))
        finally:
            keyfile.unlink(missing_ok=True)


def work_dir(home: Path, file_id: int, tag: str) -> Path:
    """A fresh 0700 dir on the internal disk for one encryption or decryption."""
    root = Path(home) / "staging" / "crypt"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    d = root / f"{int(file_id)}-{tag}"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(mode=0o700)
    return d


def clean(d: Path | None) -> None:
    if d is not None:
        shutil.rmtree(d, ignore_errors=True)


def prune_stale(home: Path, max_age_s: float = 3600.0, now: float | None = None) -> int:
    """Remove crypt work dirs left by a crash (they may hold plaintext). Run at service start
    (max_age_s=0: nothing is in flight yet) and hourly for anything older than an hour."""
    import time

    root = Path(home) / "staging" / "crypt"
    if not root.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - max_age_s
    n = 0
    for d in root.iterdir():
        try:
            if d.stat().st_mtime <= cutoff:
                shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink(missing_ok=True)
                n += 1
        except OSError:
            pass
    return n
