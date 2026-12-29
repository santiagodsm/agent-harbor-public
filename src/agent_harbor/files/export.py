"""Hand a filed copy back to its caller (W10: `/find` -> [Send], FP section 9).

The caller never reads HomeData itself (only harbor-files does, FP 3.5). On request the service
copies the filed file, through the bounded HomeData layer with a read-back hash, to the caller's
own internal-disk spool: `<home>/spool/files-out/<caller>/export/<file_id>-<sha8>[.<ext>]`. The
caller sends it and deletes it. Telegram bots can send at most 50 MB, so larger files are refused.
Encrypted files (W18): the `.age` copy is decrypted on the internal disk with the private key
from the mini Keychain (files/secure.py) and checked against the original hash; while the key
is not in the Keychain the answer is "not available yet" (409), never a prompt.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from agent_harbor.files import crypto, secure
from agent_harbor.files.callers import Caller
from agent_harbor.files.homedata import DriveUnavailable
from agent_harbor.files.pipeline import Pipeline

MAX_EXPORT_BYTES = 50 * 1024 * 1024
# review fix wave B (finding 5): a decrypted copy of an encrypted (or sensitive) file goes only to
# the owner's bot. Agents (Shelly's files tool) can find it and see its catalog row, never its bytes.
ENCRYPTED_EXPORT_CALLERS = frozenset({"pilot"})


class ExportError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def export_dir(p: Pipeline, caller: str) -> Path:
    return p.cfg.spool_out / caller / "export"


def export(p: Pipeline, caller: Caller, file_id: int) -> dict:
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None or not caller.allows(f["scope"]):
        raise ExportError("not found", 404)
    if f["status"] != "filed" or not f["final_path"]:
        raise ExportError(f"file is {f['status']}, not filed")
    if (f["encrypted"] or f["sensitivity"] == "sensitive") and caller.name not in ENCRYPTED_EXPORT_CALLERS:
        raise ExportError("encrypted files are sent only to the owner's bot", 403)
    if int(f["size"]) > MAX_EXPORT_BYTES:
        raise ExportError("larger than 50 MB, the most a Telegram bot can send", 413)
    d = export_dir(p, caller.name)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = f"{int(file_id)}-{f['sha256'][:8]}" + (f".{f['ext']}" if f["ext"] else "")
    dest = d / name
    if f["encrypted"]:
        try:
            secure.decrypt_to(p, f, dest, tag="x")
        except crypto.KeyUnavailable as e:
            raise ExportError(f"not available yet: {e}") from e
        except crypto.CryptoUnavailable as e:
            raise ExportError(f"not available yet: {e}") from e
        except DriveUnavailable as e:
            raise ExportError(str(e), 503) from e
        except (crypto.CryptoError, OSError) as e:
            raise ExportError(f"could not decrypt the filed copy: {e}", 500) from e
        return {"path": str(dest), "name": f["original_name"], "size": int(f["size"])}
    try:
        p.homedata.copy_out(PurePosixPath(f["final_path"]), dest, f["sha256"], int(f["size"]), tag="x")
    except DriveUnavailable as e:
        raise ExportError(str(e), 503) from e
    except OSError as e:
        raise ExportError(f"could not read the filed copy: {e}", 500) from e
    return {"path": str(dest), "name": f["original_name"], "size": int(f["size"])}
