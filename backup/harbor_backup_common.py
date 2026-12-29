#!/usr/bin/python3
"""Shared helpers for harbor-backup, harbor-restore and harbor-backup-pull (stdlib, 3.9+)."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time

HDIUTIL = "/usr/bin/hdiutil"  # legacy .dmg images only (restore of backups made before 2026-10-26)
SQLITE3 = "/usr/bin/sqlite3"
OPENSSL = "/usr/bin/openssl"

# Backup format since 2026-10-26 (WP1): a plain file, nothing is ever mounted.
#   <prefix>-YYYYMMDD-HHMM.tgz.enc  = openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 -salt
#                                     of a gzip'd tar of the backup tree (MANIFEST.txt inside)
#   <prefix>-YYYYMMDD-HHMM.sha256   = sha256 of the .tgz.enc (corruption check without the passphrase)
# Decrypt by hand (the design notes):
#   openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 -pass file:PASSFILE -in X.tgz.enc | tar -xzf -
ENC_SUFFIX = ".tgz.enc"
CIPHER = ["-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256"]


def log(msg: str) -> None:
    sys.stderr.write("%s\n" % msg)
    sys.stderr.flush()


def die(msg: str, code: int = 1) -> None:
    log("ERROR: %s" % msg)
    sys.exit(code)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_passphrase(path: str) -> bytes:
    """Read the passphrase file (must be a regular file, not group/world readable)."""
    try:
        st = os.stat(path)
    except OSError as exc:
        die("passphrase file unreadable: %s" % exc)
    if not stat.S_ISREG(st.st_mode):
        die("passphrase file is not a regular file")
    if st.st_mode & 0o077:
        die("passphrase file %s must not be group/world readable (chmod 600)" % path)
    with open(path, "rb") as fh:
        data = fh.read()
    data = data.rstrip(b"\r\n")
    if not data:
        die("passphrase file is empty")
    return data


def run(cmd, input_bytes=None, check=True, quiet_stderr=False):
    proc = subprocess.run(cmd, input=input_bytes, capture_output=True)
    if check and proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        die("%s failed (%d): %s" % (os.path.basename(cmd[0]), proc.returncode, err))
    return proc


# DiskImages answers EAGAIN ("Resource temporarily unavailable") or EBUSY when another image is
# being attached, created or detached at the same moment (another job, a parallel test run, or the
# previous detach still settling). Those are retried; anything else (wrong passphrase) is not.
TRANSIENT_HDIUTIL = ("Resource temporarily unavailable", "Resource busy")
HDIUTIL_ATTEMPTS = 6


def detach_devices_of(image: str) -> None:
    """Force-detach every device still attached from `image`. A failed attach can leave the
    image attached but unmounted; while it is, every new attach of it fails with EAGAIN."""
    import plistlib
    proc = subprocess.run([HDIUTIL, "info", "-plist"], capture_output=True)
    if proc.returncode != 0:
        return
    try:
        info = plistlib.loads(proc.stdout)
    except Exception:
        return
    want = os.path.realpath(image)
    for img in info.get("images", []):
        if os.path.realpath(img.get("image-path", "")) != want:
            continue
        devs = sorted(e.get("dev-entry", "") for e in img.get("system-entities", []))
        if devs and devs[0]:
            subprocess.run([HDIUTIL, "detach", "-force", "-quiet", devs[0]], capture_output=True)


def run_hdiutil(args, input_bytes=None, cleanup=None, image=None):
    """Run hdiutil, retrying transient DiskImages errors with backoff; die on any other failure.

    -quiet is deliberately not used: it also suppresses the error text needed to tell a
    transient failure from a real one. Before each retry, `cleanup` (a partial output file) is
    removed and any device left attached from `image` is detached."""
    cmd = [HDIUTIL] + list(args)
    for attempt in range(1, HDIUTIL_ATTEMPTS + 1):
        proc = subprocess.run(cmd, input=input_bytes, capture_output=True)
        if proc.returncode == 0:
            return proc
        err = proc.stderr.decode(errors="replace")
        lines = [ln for ln in err.splitlines() if ln.strip() and "deprecated" not in ln]
        if attempt < HDIUTIL_ATTEMPTS and any(t in err for t in TRANSIENT_HDIUTIL):
            log("hdiutil %s: transient error, retry %d/%d" % (args[0], attempt, HDIUTIL_ATTEMPTS - 1))
            if cleanup and os.path.exists(cleanup):
                os.remove(cleanup)
            if image:
                detach_devices_of(image)
            time.sleep(min(attempt, 5))
            continue
        die("hdiutil %s failed (%d): %s" % (args[0], proc.returncode, " ".join(lines).strip()))
    return None  # not reached


def attach_image(image: str, passphrase: bytes, mountpoint: str) -> None:
    os.makedirs(mountpoint, mode=0o700, exist_ok=True)
    run_hdiutil(
        ["attach", "-stdinpass", "-readonly", "-nobrowse", "-mountpoint", mountpoint, image],
        input_bytes=passphrase, image=image,
    )


def detach_image(mountpoint: str) -> None:
    proc = subprocess.run([HDIUTIL, "detach", "-quiet", mountpoint], capture_output=True)
    if proc.returncode != 0:
        subprocess.run([HDIUTIL, "detach", "-force", "-quiet", mountpoint], capture_output=True)


def tempdir(prefix: str) -> str:
    return tempfile.mkdtemp(prefix=prefix)


def walk_files(root: str):
    for dirpath, _dirs, files in os.walk(root):
        for f in sorted(files):
            full = os.path.join(dirpath, f)
            yield os.path.relpath(full, root), full


def write_manifest(root: str) -> str:
    """Write MANIFEST.txt (sha256 + relative path per line) inside root; return its path."""
    lines = []
    for rel, full in walk_files(root):
        if rel == "MANIFEST.txt":
            continue
        lines.append("%s  %s" % (sha256_file(full), rel))
    path = os.path.join(root, "MANIFEST.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + ("\n" if lines else ""))
    return path


def verify_manifest(root: str):
    """Return (ok: bool, problems: list[str]) comparing files under root to MANIFEST.txt."""
    path = os.path.join(root, "MANIFEST.txt")
    problems = []
    if not os.path.isfile(path):
        return False, ["MANIFEST.txt missing"]
    listed = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            digest, rel = line.split("  ", 1)
            listed.add(rel)
            full = os.path.join(root, rel)
            if not os.path.isfile(full):
                problems.append("missing: %s" % rel)
            elif sha256_file(full) != digest:
                problems.append("hash mismatch: %s" % rel)
    for rel, _full in walk_files(root):
        if rel != "MANIFEST.txt" and rel not in listed:
            problems.append("not in manifest: %s" % rel)
    return not problems, problems


def sqlite_ro_uri(db: str) -> str:
    """Read-only, immutable URI: opens WAL and rollback databases alike without creating -shm/-wal
    files and without needing write access to the directory (verified with /usr/bin/sqlite3 3.54)."""
    from urllib.parse import quote
    return "file:%s?mode=ro&immutable=1" % quote(os.path.abspath(db))


def sqlite_integrity(db: str) -> str:
    proc = run([SQLITE3, sqlite_ro_uri(db), "PRAGMA integrity_check;"], check=False)
    out = proc.stdout.decode(errors="replace").strip()
    if proc.returncode != 0:
        return "error: %s" % proc.stderr.decode(errors="replace").strip()
    return out


def sqlite_row_counts(db: str):
    proc = run(
        [SQLITE3, sqlite_ro_uri(db),
         "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"],
        check=False,
    )
    counts = []
    for table in proc.stdout.decode().split():
        c = run([SQLITE3, sqlite_ro_uri(db), 'SELECT count(*) FROM "%s";' % table], check=False)
        counts.append((table, c.stdout.decode().strip()))
    return counts


# ---- plain encrypted files (WP1, 2026-10-26) ----------------------------------------------------

def stem(name: str) -> str:
    """agent-harbor-20261026-0315.tgz.enc -> agent-harbor-20261026-0315 (names hold no other dot)."""
    return name.split(".", 1)[0]


def make_tgz(src_dir: str, out_path: str) -> None:
    import tarfile
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for rel, full in walk_files(src_dir):
            tar.add(full, arcname=rel, recursive=False)


def encrypt_file(src: str, dst: str, passphrase_file: str) -> None:
    """openssl enc with the passphrase read from a 0600 file (never argv)."""
    read_passphrase(passphrase_file)  # refuses group/world readable or empty files
    run([OPENSSL, "enc", "-e"] + CIPHER + ["-salt", "-pass", "file:" + passphrase_file,
                                           "-in", src, "-out", dst])
    os.chmod(dst, 0o600)


def decrypt_file(src: str, dst: str, passphrase_file: str) -> bool:
    """False on a wrong passphrase or a damaged file (openssl reports 'bad decrypt')."""
    read_passphrase(passphrase_file)
    proc = run([OPENSSL, "enc", "-d"] + CIPHER + ["-pass", "file:" + passphrase_file,
                                                  "-in", src, "-out", dst], check=False)
    if proc.returncode != 0:
        try:
            os.remove(dst)
        except OSError:
            pass
        return False
    os.chmod(dst, 0o600)
    return True


def safe_extract_tgz(tgz: str, out_dir: str) -> None:
    """Extract only regular files and directories with relative, non-escaping names (Python 3.9
    has no tarfile filters). Dies on anything else."""
    import tarfile
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    base = os.path.realpath(out_dir)
    with tarfile.open(tgz, mode="r:gz") as tar:
        for m in tar.getmembers():
            name = m.name
            parts = name.split("/")
            if (not name or name.startswith("/") or ".." in parts
                    or not (m.isreg() or m.isdir())):
                die("refusing unsafe archive member: %r" % name)
            target = os.path.realpath(os.path.join(base, name))
            if not target.startswith(base + os.sep):
                die("refusing archive member outside the output dir: %r" % name)
            if m.isdir():
                os.makedirs(target, mode=0o700, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            src = tar.extractfile(m)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as fh, src:
                shutil.copyfileobj(src, fh)


def write_sidecar(path: str) -> str:
    digest = sha256_file(path)
    sidecar = os.path.join(os.path.dirname(path), stem(os.path.basename(path)) + ".sha256")
    tmp = sidecar + ".part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("%s  %s\n" % (digest, os.path.basename(path)))
    os.replace(tmp, sidecar)
    return digest
