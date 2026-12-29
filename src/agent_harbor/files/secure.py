"""Filing with encryption at rest, the hold when the key is missing, and decryption (W18, task 0052).

Used by exit.py (filing), export.py ([Send]), reprocess.py and the service loop. FP section 7
step 4: "Encrypt in staging if sensitive; copy to `<dest>.partial-<id>`; read back and compare
SHA-256 (of the plaintext before encryption and of the stored bytes)".

Encrypted filing of one file (inbox copy on HomeData -> `<dest>.age` in the library):
  1. inbox -> `<home>/staging/crypt/<id>-e/plain` (internal disk), read back and compared with the
     plaintext SHA-256 (`file.sha256`), so we encrypt exactly the bytes that were received;
  2. `age -e -r <recipient>...` -> `cipher` (internal disk), checked to start with the age header;
  3. the ciphertext's SHA-256 and size are recorded in the catalog BEFORE copying (`stored_sha256`),
     so a resumed filing recognises its own finished copy and never re-encrypts over it;
  4. cipher -> `<dest>.age.partial-<id>` -> read back + compare -> rename (HomeData.copy_in);
  5. the work dir (plaintext) is removed in every case (finally), and stale ones at start.
The `.meta.json` sidecar of an encrypted file is written as `<stem>.meta.json.age` (age through
stdin/stdout, no plaintext file). The inbox copy goes only after the stored copy verifies (exit.py).

Hold: if the file must be encrypted and encryption is unavailable (no `age`, no public key), the
file leaves `filing` for HELD_STATUS (`failed`) with `hold_reason = 'encryption_unavailable'`, its
inbox copy untouched. The caller gets one `held` event, the incident spool one line per day. The
service releases held files (back to `filing`, hold cleared) only when `Age.status()` says
encryption can run, then writes a `fixed` incident line.
Why `failed` and not `filing` (review fix wave B, finding 1): the previous code (3ef4a8a) resumes
every `filing` row and knows nothing about encryption, so after a rollback it would file a held
file in clear. `failed` is a status that code never picks up again (no resume, not decidable, no
reprocess), and it is already allowed by the 0001 CHECK, so no schema rebuild is needed.
A held file is therefore `status = 'failed' AND hold_reason IS NOT NULL` (HELD_SQL).
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import timedelta
from pathlib import Path, PurePosixPath

from agent_harbor.db.repository import iso
from agent_harbor.files import crypto
from agent_harbor.files.homedata import DriveUnavailable, HashMismatch, sha256_file
from agent_harbor.files.paths import meta_path
from agent_harbor.files.pipeline import Pipeline

log = logging.getLogger("agent_harbor.files.secure")

INCIDENT_SERVICE = "harbor_files_encryption"
AGE_SUFFIX = ".age"


def encrypted_name(final: PurePosixPath) -> PurePosixPath:
    """FP 7 step 2: sensitive -> `.age` appended to the code-built name."""
    return final if final.name.endswith(AGE_SUFFIX) else final.with_name(final.name + AGE_SUFFIX)


def encrypted_meta_path(final: PurePosixPath) -> PurePosixPath:
    """`x_sha8.pdf.age` -> `x_sha8.pdf.meta.json.age` (plain files keep `x_sha8.meta.json`)."""
    plain = final.with_name(final.name[: -len(AGE_SUFFIX)]) if final.name.endswith(AGE_SUFFIX) else final
    m = plain.with_name(plain.name + ".meta.json")
    return m.with_name(m.name + AGE_SUFFIX)


def needs_encryption(f) -> bool:
    """`f`: a file row joined with its category path as `category`."""
    keys = f.keys() if hasattr(f, "keys") else f
    cat = f["category"] if "category" in keys else None
    return crypto.requires_encryption(f["sensitivity"], cat, f["subfolder"])


# ---- encrypted filing --------------------------------------------------------------------------


def copy_encrypted(p: Pipeline, f, inbox: PurePosixPath, final: PurePosixPath) -> None:
    """Steps 1-4 above for a file whose `final` does not hold a verified copy yet. Raises
    DriveUnavailable (retry), CryptoUnavailable (hold), CryptoError / OSError (failure)."""
    fid, size = int(f["file_id"]), int(f["size"])
    work = crypto.work_dir(p.cfg.home, fid, "e")
    try:
        plain, cipher = work / "plain", work / "cipher.age"
        p.homedata.copy_out(inbox, plain, f["sha256"], size, tag=str(fid))  # plaintext hash checked
        p.age.encrypt_file(plain, cipher, size)
        plain.unlink(missing_ok=True)  # the plaintext is gone before anything is sent to HomeData
        c_sha, c_size = sha256_file(cipher), cipher.stat().st_size
        with p.db.tx() as c:
            c.execute(
                "UPDATE file SET stored_sha256 = ?, stored_size = ? WHERE file_id = ?",
                (c_sha, c_size, fid),
            )
        p.homedata.copy_in(cipher, final, c_sha, c_size, tag=str(fid))
    finally:
        crypto.clean(work)


def stored_matches(p: Pipeline, f, final: PurePosixPath) -> bool:
    """The library already holds the copy this row recorded (a resume after a crash)."""
    want = f["stored_sha256"]
    if not want:
        return False
    return p.homedata.sha256(final, int(f["stored_size"] or f["size"])) == want


def verify_stored(p: Pipeline, file_id: int, final: PurePosixPath) -> None:
    """Independent read-back of the stored ciphertext: the inbox copy goes only if this passes."""
    r = p.db.one("SELECT stored_sha256, stored_size, size FROM file WHERE file_id = ?", (file_id,))
    got = p.homedata.sha256(final, int(r["stored_size"] or r["size"]))
    if not r["stored_sha256"] or got != r["stored_sha256"]:
        raise HashMismatch(f"stored copy hash {str(got)[:12]} != {str(r['stored_sha256'])[:12]}")


def write_meta(p: Pipeline, final: PurePosixPath, data: bytes, encrypted: bool) -> PurePosixPath:
    if not encrypted:
        rel = meta_path(final)
        p.homedata.write_bytes(rel, data)
        return rel
    rel = encrypted_meta_path(final)
    p.homedata.write_bytes(rel, p.age.encrypt_bytes(data))
    return rel


# ---- hold while the key is missing ------------------------------------------------------------


# status of a held file and the predicate that finds them (see the module docstring)
HELD_STATUS = "failed"
HELD_SQL = "status = 'failed' AND hold_reason IS NOT NULL"


def hold(p: Pipeline, file_id: int, why: str) -> None:
    """Keep the file in the inbox, out of `filing` (HELD_STATUS). First hold: event + incident line."""
    now = p.db.now()
    with p.db.tx() as c:
        prev = c.execute("SELECT held_at FROM file WHERE file_id = ?", (file_id,)).fetchone()
        cur = c.execute(
            "UPDATE file SET status = ?, hold_reason = ?, held_at = COALESCE(held_at, ?), last_error = ?,"
            " updated_at = ? WHERE file_id = ? AND status = 'filing'",
            (HELD_STATUS, crypto.HOLD_REASON, now, why[:500], now, file_id),
        )
        first = cur.rowcount == 1 and prev is not None and prev[0] is None
        c.execute(
            "UPDATE job SET status = 'waiting', error = ? WHERE file_id = ? AND stage = 'file'",
            (f"held: {why}"[:500], file_id),
        )
    if not first:
        return
    log.warning("file %s held in the inbox: %s", file_id, why)
    p.emit(
        "held",
        file_id,
        {
            "reason": crypto.HOLD_REASON,
            "message": "kept in the inbox: it must be encrypted and the encryption key is not set up"
            " yet; it is filed (encrypted) as soon as the key is there",
        },
    )
    write_incident(
        p,
        "alert",
        "warning",
        "Files held: encryption key missing",
        f"A sensitive file was kept in the inbox and not filed: {why}. Nothing is filed in clear."
        " Set up the age key (the design notes); held files are then filed by themselves.",
    )


def held_count(p: Pipeline) -> int:
    r = p.db.one(f"SELECT COUNT(*) AS n FROM file WHERE {HELD_SQL}")
    return int(r["n"]) if r else 0


def release_held(p: Pipeline) -> int:
    """Encryption can run again: held files go back to `filing` (hold cleared, `held_at` kept so a
    new hold of the same file does not repeat the event). The caller files them right after."""
    now = p.db.now()
    with p.db.tx() as c:
        cur = c.execute(
            f"UPDATE file SET status = 'filing', hold_reason = NULL, updated_at = ? WHERE {HELD_SQL}",
            (now,),
        )
    return int(cur.rowcount or 0)


def normalize_legacy_holds(p: Pipeline) -> int:
    """Rows held by the wave B build before this fix sat in `filing` with a hold reason: move them
    to HELD_STATUS so the previous code could never resume them. Idempotent; run at start."""
    now = p.db.now()
    with p.db.tx() as c:
        cur = c.execute(
            "UPDATE file SET status = ?, updated_at = ? WHERE status = 'filing' AND hold_reason IS NOT NULL",
            (HELD_STATUS, now),
        )
    return int(cur.rowcount or 0)


def release_note(p: Pipeline, n: int) -> None:
    write_incident(
        p,
        "fixed",
        "info",
        "Files held: encryption key found",
        f"The age key is set up; {n} held file(s) are being filed encrypted.",
    )


def write_incident(
    p: Pipeline, kind: str, severity: str, title: str, message: str, key: str | None = None
) -> Path | None:
    """One line into the incident spool the coordinator already reads (agent_harbor.incidents
    format v1; `.tmp-` then rename). The id carries the day and kind, so a held file every tick
    is still ONE event per day; the incident dedupes on the service name."""
    spool = p.cfg.home / "spool" / "incidents"
    day = time.strftime("%Y%m%d", time.gmtime())
    eid = f"files-encryption-{kind}-{key}-{day}" if key else f"files-encryption-{kind}-{day}"
    body = {
        "v": 1,
        "id": eid,
        "source": "harbor",
        "service": INCIDENT_SERVICE,
        "severity": severity,
        "kind": kind,
        "title": title,
        "message": message,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        spool.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = spool / f"{eid}.json"
        if dest.exists() or (spool / "done" / dest.name).exists():
            return None
        tmp = spool / f".tmp-{eid}-{os.getpid()}"
        tmp.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
        os.replace(tmp, dest)
        return dest
    except OSError:
        log.exception("could not write the encryption incident line")
        return None


# ---- decryption (to the internal disk only) ---------------------------------------------------


def decrypt_to(p: Pipeline, f, dest: Path, tag: str) -> None:
    """Filed `.age` copy -> plaintext at `dest` (internal disk), verified against `file.sha256`.
    Raises KeyUnavailable ("not available yet"), CryptoUnavailable, CryptoError, DriveUnavailable,
    OSError. The ciphertext and the key file live only in a 0700 work dir, removed afterwards."""
    fid = int(f["file_id"])
    work = crypto.work_dir(p.cfg.home, fid, tag)
    try:
        key = p.age.identity()  # fail fast before copying anything: no key, nothing to do
        cipher = work / "cipher.age"
        p.homedata.copy_out(
            PurePosixPath(f["final_path"]),
            cipher,
            f["stored_sha256"],
            int(f["stored_size"] or f["size"]),
            tag=tag,
        )
        out = work / "plain"
        p.age.decrypt_file(cipher, out, int(f["size"]), key=key)
        del key
        if sha256_file(out) != f["sha256"]:
            raise HashMismatch("the decrypted file does not match the original hash")
        dest.unlink(missing_ok=True)
        os.replace(out, dest)
    finally:
        crypto.clean(work)


# ---- files filed in clear that must be encrypted ------------------------------------------------


# review fix wave B (finding 4): per-file backoff, so one bad file neither blocks the others nor
# re-reads HomeData every tick. Delay after the n-th failure: 60 s * 2**(n-1), at most 1 h; after
# MAX_ENCRYPT_ATTEMPTS failures the file is skipped (stays in clear, as before) with ONE incident line.
ENCRYPT_RETRY_BASE_S = 60
ENCRYPT_RETRY_CAP_S = 3600
MAX_ENCRYPT_ATTEMPTS = 5


def encrypt_backoff_s(attempts: int) -> int:
    return int(min(ENCRYPT_RETRY_CAP_S, ENCRYPT_RETRY_BASE_S * 2 ** max(0, attempts - 1)))


def encrypt_backlog(p: Pipeline, limit: int = 2) -> int:
    """Encrypt filed files that need it but are stored in clear: files filed before W18, and files
    that became sensitive later (a refresh verdict). Runs only when encryption is available;
    bounded per tick (`limit` attempts, successful or not). Idempotent across crashes (the stored
    hash is recorded before the copy). A failing file is backed off (encrypt_retry, 0005) and the
    next one is tried; DriveUnavailable / CryptoUnavailable still stop the tick (not the file's fault).
    Returns the number of files encrypted."""
    if p.age.status() is not None:
        return 0
    now = p.db.now()
    done = tried = 0
    for f in p.db.query(
        "SELECT f.*, c.path AS category FROM file f LEFT JOIN category c ON c.category_id = f.category_id"
        " LEFT JOIN encrypt_retry r ON r.file_id = f.file_id"
        " WHERE f.status = 'filed' AND f.encrypted = 0 AND f.final_path IS NOT NULL"
        " AND f.final_path NOT LIKE '%.age' AND (r.file_id IS NULL OR (r.gave_up = 0 AND r.next_at <= ?))"
        " ORDER BY f.file_id",
        (now,),
    ):
        if tried >= limit:
            break
        if not needs_encryption(f):
            continue
        tried += 1
        try:
            with p.work_lock:
                _encrypt_filed(p, f)
        except (DriveUnavailable, crypto.CryptoUnavailable):
            raise  # the drive or the key, not this file: the whole tick stops, as before
        except Exception as e:  # noqa: BLE001 - any per-file failure is recorded and backed off
            _encrypt_failed(p, int(f["file_id"]), f"{type(e).__name__}: {e}")
            continue
        with p.db.tx() as c:
            c.execute("DELETE FROM encrypt_retry WHERE file_id = ?", (int(f["file_id"]),))
        done += 1
    return done


def _encrypt_failed(p: Pipeline, fid: int, why: str) -> None:
    r = p.db.one("SELECT attempts FROM encrypt_retry WHERE file_id = ?", (fid,))
    attempts = (int(r["attempts"]) if r else 0) + 1
    gave_up = attempts >= MAX_ENCRYPT_ATTEMPTS
    nxt = iso(p.db.clock() + timedelta(seconds=encrypt_backoff_s(attempts)))
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "INSERT INTO encrypt_retry (file_id, attempts, next_at, gave_up, last_error, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(file_id) DO UPDATE SET attempts = excluded.attempts,"
            " next_at = excluded.next_at, gave_up = excluded.gave_up, last_error = excluded.last_error,"
            " updated_at = excluded.updated_at",
            (fid, attempts, nxt, int(gave_up), why[:500], now),
        )
    if not gave_up:
        log.warning("encrypting filed file %s failed (try %s), next after %s: %s", fid, attempts, nxt, why)
        return
    log.error("encrypting filed file %s failed %s times; skipped until a human looks: %s", fid, attempts, why)
    write_incident(
        p,
        "alert",
        "warning",
        "A filed file could not be encrypted",
        f"File {fid} must be encrypted but is still stored in clear: {attempts} attempts failed"
        f" ({why[:200]}). It is skipped now; the other files go on. To retry it: delete its row from"
        " encrypt_retry in files.sqlite (the design notes).",
        key=f"giveup-{fid}",
    )


def _encrypt_filed(p: Pipeline, f) -> None:
    from agent_harbor.files import catalog
    from agent_harbor.files.exit import _meta  # late import: exit imports this module

    fid = int(f["file_id"])
    old = PurePosixPath(f["final_path"])
    if old.name.endswith(AGE_SUFFIX):
        # final_path already names an .age copy: never treat it as the clear copy to delete
        log.warning("file %s: final_path is .age but encrypted=0; left for a human", fid)
        return
    new = encrypted_name(old)
    if not stored_matches(p, f, new):
        if not p.homedata.exists(old):
            raise OSError(f"filed copy of file {fid} is missing; not encrypted")
        copy_encrypted(p, f, old, new)
    verify_stored(p, fid, new)
    write_meta(p, new, _meta(p, fid, str(new)), True)
    # the encrypted copy and its sidecar are verified: now remove every clear copy
    p.homedata.unlink(old)
    p.homedata.unlink(meta_path(old))
    for d in p.db.query(
        "SELECT derived_id, path FROM derived WHERE file_id = ? AND path IS NOT NULL", (fid,)
    ):
        p.homedata.unlink(PurePosixPath(d["path"]))
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET final_path = ?, encrypted = 1, sensitivity = 'sensitive', updated_at = ?"
            " WHERE file_id = ?",
            (str(new), now, fid),
        )
        c.execute(
            "UPDATE derived SET path = NULL, inline = NULL WHERE file_id = ? AND path IS NOT NULL", (fid,)
        )
        c.execute("DELETE FROM file_text WHERE file_id = ?", (fid,))
        catalog.reindex(c, fid)
    p.mark_dirty(f["scope"])
    log.info("file %s was stored in clear and is now encrypted", fid)
