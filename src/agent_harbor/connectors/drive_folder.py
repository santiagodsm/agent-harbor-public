"""Read and write the local Google Drive for desktop folder (the design notes).

The folder is `~/Library/CloudStorage/GoogleDrive-<account>/` (a File Provider location) with
`My Drive/` and, when present, `Shared drives/` inside. In streaming mode a file is downloaded when
it is opened, and offline that can hang, so every access runs in a child process with a hard
timeout (`_subproc.run_child`): listing 10 s, reading or writing 60 s per file. A timeout raises
DriveUnavailable ("unavailable now"); the caller retries later, and `DriveHealth` says when Drive
has been unreachable for 2 h (then, and only then, an incident).

Boundaries, all checked twice (lexically here, then on the resolved real path in the child, so a
symlink cannot lead out):
- every path is relative to the account folder, with no `..` and no absolute parts;
- reads stay inside the account folder (My Drive, Shared drives, anything Drive shows there);
- changes (write, mkdir, delete, move) only inside `My Drive/` or one shared drive
  (`Shared drives/<name>/`), never the account folder, `My Drive` or a shared drive itself
  (task 0063: the whole Drive, no Shelly folder);
- a write creates a new file; replacing an existing one needs `replace=True` and first keeps a
  copy of the old content next to it, "<name> (previous YYYY-MM-DD HHMMSS)<ext>" (task 0063: the
  versioned copy, not an Ask, so nothing is ever lost and no question is needed);
  The copy is made under a hidden temp name and gets its visible name only once complete;
- never replaces or deletes a folder with content or a link; written to a temporary name and
  renamed so Drive for desktop never uploads half a file; our hidden `.harbor-tmp-` leftovers
  older than 1 h are swept from the folder on each change there;
- Google Docs/Sheets/Slides pointer files (.gdoc, .gsheet, ...) are never replaced, deleted or
  moved.

Deleting and moving existing files are risky (PA 4.2 item 3): this module does them when asked;
the risky-actions hook (rule `3-drive-delete-move`, block mode) asks for one approval of the exact
command first. That hook is a tripwire for honest mistakes and simple injections, not a boundary
(workers have no sandbox, accepted by the owner); the real recovery is Drive's 30-day trash and
version history.

Run from the worker (its pinned Python has Full Disk Access), never from the coordinator, and never
inside an asyncio loop (each call blocks for at most its timeout; async callers use a thread).
"""

from __future__ import annotations

import base64
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from agent_harbor.connectors._subproc import ConnectorError, child_main, run_child

LIST_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 60.0
WRITE_TIMEOUT_S = 60.0
MAX_READ_BYTES = 20 * 1024 * 1024  # read_bytes goes through a pipe as base64; bigger -> copy_to
MAX_LIST_ENTRIES = 5000
UNREACHABLE_INCIDENT_S = 2 * 3600
MY_DRIVE = "My Drive"
# Google Docs, Sheets, Slides... appear as small pointer files; replacing, deleting or moving one
# by hand can break the link to the real document, so those are refused (task 0063 review).
POINTER_SUFFIXES = (".gdoc", ".gsheet", ".gslides", ".gdraw", ".gform", ".gmap", ".gsite", ".gjam")
TMP_MARK = ".harbor-tmp-"  # hidden temp files: `.<name>.harbor-tmp-...`
TMP_MAX_AGE_S = 3600  # leftovers older than this are swept on each change in that folder
SHARED_DRIVES = "Shared drives"
DEFAULT_CLOUDSTORAGE = Path.home() / "Library" / "CloudStorage"


class DriveError(ConnectorError):
    code = "drive_error"


class DriveUnavailable(DriveError):
    """Drive did not answer in time (offline streaming file, File Provider hang)."""

    code = "unavailable"


class DrivePathRefused(DriveError):
    """The path is outside what this connector may touch."""

    code = "refused"


class DriveNotFound(DriveError):
    code = "not_found"


_ERRORS = {c.code: c for c in (DriveUnavailable, DrivePathRefused, DriveNotFound)}


def account_root(account: str, cloudstorage: Path | str = DEFAULT_CLOUDSTORAGE) -> Path:
    """The Drive for desktop folder of one Google account."""
    if not account or "/" in account or account.startswith("."):
        raise DrivePathRefused("bad account name")
    return Path(cloudstorage) / f"GoogleDrive-{account}"


def clean_relpath(rel: str) -> PurePosixPath:
    """Lexical check: a relative path with no `..`, `.` or empty parts. "" means the root."""
    if rel in ("", "."):
        return PurePosixPath()
    p = PurePosixPath(rel)
    if p.is_absolute() or "\x00" in rel:
        raise DrivePathRefused(f"path must be relative: {rel!r}")
    if any(part in ("..", ".", "") for part in rel.split("/")):
        raise DrivePathRefused(f"path may not contain '..' or empty parts: {rel!r}")
    return p


def changeable(p: PurePosixPath) -> bool:
    """True for a path strictly inside `My Drive/` or inside one `Shared drives/<name>/`.
    The account folder, `My Drive` and each shared drive itself can never be changed."""
    parts = p.parts
    if parts[:1] == (MY_DRIVE,):
        return len(parts) >= 2
    if parts[:1] == (SHARED_DRIVES,):
        return len(parts) >= 3
    return False


def _refuse_pointer(name: str) -> None:
    if name.lower().endswith(POINTER_SUFFIXES):
        raise DrivePathRefused(
            f"{name!r} is a Google Docs/Sheets/Slides pointer file: it cannot be replaced, deleted or "
            "moved here (open it in Google Drive instead)"
        )


def _require_changeable(p: PurePosixPath) -> None:
    if not changeable(p):
        raise DrivePathRefused(
            f"changes are allowed only inside '{MY_DRIVE}/' or '{SHARED_DRIVES}/<drive>/': {str(p)!r}"
        )


@dataclass
class DriveEntry:
    name: str
    is_dir: bool
    size: int
    mtime: float


class DriveFolder:
    """One account's Drive for desktop folder. All methods block for at most their timeout."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def list_dir(self, rel: str = "My Drive", *, timeout: float = LIST_TIMEOUT_S) -> list[DriveEntry]:
        """Names, sizes and dates in one folder (metadata only; no file is opened)."""
        p = clean_relpath(rel)
        result = self._call({"op": "list", "rel": str(p)}, timeout)
        return [DriveEntry(**e) for e in result]

    def read_bytes(
        self, rel: str, *, max_bytes: int = MAX_READ_BYTES, timeout: float = READ_TIMEOUT_S
    ) -> bytes:
        """The content of one file (refused above `max_bytes`; use copy_to for big files)."""
        p = clean_relpath(rel)
        if not p.parts:
            raise DrivePathRefused("a file path is required")
        result = self._call(
            {"op": "read", "rel": str(p), "max_bytes": min(int(max_bytes), MAX_READ_BYTES)},
            timeout,
        )
        return base64.b64decode(result)

    def copy_to(self, rel: str, dest: Path | str, *, timeout: float = READ_TIMEOUT_S) -> int:
        """Copy one file to `dest` (an absolute path that must not exist yet, outside the Drive
        folder), e.g. into the file pipeline's spool. Returns the byte count."""
        p = clean_relpath(rel)
        dest = Path(dest)
        if not p.parts or not dest.is_absolute():
            raise DrivePathRefused("a file path and an absolute destination are required")
        return self._call({"op": "copy", "rel": str(p), "dest": str(dest)}, timeout)

    def write_bytes(
        self, rel: str, data: bytes, *, replace: bool = False, timeout: float = WRITE_TIMEOUT_S
    ) -> str | None:
        """Create a file (missing folders are created). An existing file is refused unless
        `replace`; then the old content is first kept as a sibling copy, whose path is returned."""
        p = clean_relpath(rel)
        _require_changeable(p)
        if replace:
            _refuse_pointer(p.name)
        return self._call(
            {
                "op": "write",
                "rel": str(p),
                "data": base64.b64encode(data).decode(),
                "replace": bool(replace),
                "stamp": time.strftime("%Y-%m-%d %H%M%S"),
            },
            timeout,
        )

    def mkdir(self, rel: str, *, timeout: float = WRITE_TIMEOUT_S) -> bool:
        """Create a folder (and missing parents). False when it already existed."""
        p = clean_relpath(rel)
        _require_changeable(p)
        return self._call({"op": "mkdir", "rel": str(p)}, timeout)

    def delete(self, rel: str, *, timeout: float = WRITE_TIMEOUT_S) -> None:
        """Delete one file or one EMPTY folder (Drive keeps it in its trash for 30 days).
        Needs the owner's approval (risky item 3), enforced by the risky-actions hook."""
        p = clean_relpath(rel)
        _require_changeable(p)
        _refuse_pointer(p.name)
        self._call({"op": "delete", "rel": str(p)}, timeout)

    def move(self, rel: str, dest_rel: str, *, timeout: float = WRITE_TIMEOUT_S) -> None:
        """Move or rename inside this account; never over an existing file or folder.
        Needs the owner's approval (risky item 3), enforced by the risky-actions hook."""
        p, d = clean_relpath(rel), clean_relpath(dest_rel)
        _require_changeable(p)
        _require_changeable(d)
        _refuse_pointer(p.name)
        _refuse_pointer(d.name)
        self._call({"op": "move", "rel": str(p), "dest_rel": str(d)}, timeout)

    def _call(self, request: dict, timeout: float):
        request["root"] = str(self.root)
        try:
            reply = run_child(__name__, request, timeout)
        except ConnectorError as e:
            if e.code == "timeout":
                raise DriveUnavailable(f"Drive unavailable now: {e}") from None
            raise
        if reply.get("ok"):
            return reply["result"]
        code = reply.get("error", "error")
        raise _ERRORS.get(code, DriveError)(reply.get("detail") or code, code)


@dataclass
class DriveHealth:
    """Kept by the caller: when Drive started failing. An incident only after 2 h of failures."""

    failing_since: float | None = None

    def success(self) -> None:
        self.failing_since = None

    def failure(self, now: float | None = None) -> bool:
        """Record a failure; True when Drive has been unreachable long enough for an incident."""
        now = time.time() if now is None else now
        if self.failing_since is None:
            self.failing_since = now
        return now - self.failing_since >= UNREACHABLE_INCIDENT_S


# ---------------------------------------------------------------- child side (touches the folder)


def _resolve(root: Path, rel: str, *, must_exist: bool = True) -> Path:
    """Real path of `rel`, refused unless it stays inside the real root (symlinks included)."""
    real_root = root.resolve(strict=True) if root.exists() else None
    if real_root is None:
        raise DriveUnavailable(f"Drive folder not found: {root}")
    target = (root / clean_relpath(rel)).resolve(strict=False)
    if target != real_root and real_root not in target.parents:
        raise DrivePathRefused("path leads outside the Drive folder")
    if must_exist and not target.exists():
        raise DriveNotFound(f"not found: {rel}")
    return target


def _list(req: dict) -> list[dict]:
    d = _resolve(Path(req["root"]), req["rel"])
    if not d.is_dir():
        raise DrivePathRefused("not a folder")
    out = []
    with os.scandir(d) as it:
        for entry in it:
            if len(out) >= MAX_LIST_ENTRIES:
                break
            try:
                st = entry.stat(follow_symlinks=False)  # metadata only; never opens the file
            except OSError:
                continue
            out.append(
                {
                    "name": entry.name,
                    "is_dir": stat.S_ISDIR(st.st_mode),
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
    return sorted(out, key=lambda e: e["name"])


def _regular_file(req: dict) -> Path:
    p = _resolve(Path(req["root"]), req["rel"])
    if not p.is_file():
        raise DrivePathRefused("not a regular file")
    return p


def _read(req: dict) -> str:
    p = _regular_file(req)
    limit = int(req["max_bytes"])
    with open(p, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise DrivePathRefused(f"file is larger than {limit} bytes; use copy_to")
    return base64.b64encode(data).decode()


def _copy(req: dict) -> int:
    root = Path(req["root"])
    src = _regular_file(req)
    dest = Path(req["dest"])
    real_root = root.resolve()
    if dest.resolve() == real_root or real_root in dest.resolve().parents:
        raise DrivePathRefused("destination may not be inside the Drive folder")
    n = 0
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrites
    except FileExistsError:
        raise DrivePathRefused("destination already exists") from None
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            while chunk := f.read(1024 * 1024):
                out.write(chunk)
                n += len(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return n


def _changeable_target(root: Path, rel: str, *, must_exist: bool) -> tuple[Path, Path]:
    """(lexical path, real path) for a change: the lexical path is no link, and the real path,
    after resolving every link in its parents, is still in a changeable area of the real root."""
    p = clean_relpath(rel)
    _require_changeable(p)
    lexical = root / p
    if lexical.is_symlink():
        raise DrivePathRefused("will not change a link")
    target = _resolve(root, str(p), must_exist=must_exist)
    real_rel = PurePosixPath(target.relative_to(root.resolve()).as_posix())
    _require_changeable(real_rel)
    return lexical, target


def _make_folders(d: Path) -> None:
    try:
        d.mkdir(parents=True, exist_ok=True)
    except (NotADirectoryError, FileExistsError):
        raise DrivePathRefused("a file is in the way of that folder path") from None


def _sweep(folder: Path, now: float | None = None) -> int:
    """Remove our own leftover temp files (`.<name>.harbor-tmp-...`, older than 1 h) in one folder
    (a killed child can leave one). Regular files only, never links; errors ignored."""
    now = time.time() if now is None else now
    removed = 0
    try:
        with os.scandir(folder) as it:
            for e in it:
                if not (e.name.startswith(".") and TMP_MARK in e.name):
                    continue
                try:
                    old = now - e.stat(follow_symlinks=False).st_mtime > TMP_MAX_AGE_S
                    if old and e.is_file(follow_symlinks=False):
                        os.unlink(e.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def _version_name(target: Path, stamp: str) -> Path:
    """`report.pdf` -> `report (previous 2026-10-28 143200).pdf`, a free name in the same folder."""
    suffix = "".join(target.suffixes[-1:])
    stem = target.name[: len(target.name) - len(suffix)] if suffix else target.name
    for n in range(100):
        extra = f" {n + 1}" if n else ""
        cand = target.with_name(f"{stem} (previous {stamp}{extra}){suffix}")
        if not cand.exists() and not cand.is_symlink():
            return cand
    raise DrivePathRefused("too many previous versions with the same time")


def _write(req: dict) -> str | None:
    root = Path(req["root"])
    lexical, target = _changeable_target(root, req["rel"], must_exist=False)
    if lexical.is_dir():
        raise DrivePathRefused("will not replace a folder")
    kept = None
    if target.parent.is_dir():
        _sweep(target.parent)
    if target.exists():
        if not req.get("replace"):
            raise DrivePathRefused("file exists; use replace (a copy of the old version is kept)")
        _refuse_pointer(target.name)
        if not target.is_file():
            raise DrivePathRefused("not a regular file")
        # keep the old content first: copy it to a hidden temp name, and only when the copy is
        # complete give it its visible "(previous ...)" name; only then replace the file
        keep = _version_name(target, str(req.get("stamp") or time.strftime("%Y-%m-%d %H%M%S")))
        part = target.parent / f".{target.name}{TMP_MARK}prev-{os.getpid()}"
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            with os.fdopen(fd, "wb") as out, open(target, "rb") as f:
                while chunk := f.read(1024 * 1024):
                    out.write(chunk)
            if keep.exists() or keep.is_symlink():  # appeared meanwhile: never over anything
                raise DrivePathRefused("the previous-version name was taken; try again")
            os.rename(part, keep)
        finally:
            part.unlink(missing_ok=True)
        kept = PurePosixPath(keep.relative_to(root.resolve()).as_posix()).as_posix()
    _make_folders(target.parent)
    tmp = target.parent / f".{target.name}{TMP_MARK}{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write(base64.b64decode(req["data"]))
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return kept


def _mkdir(req: dict) -> bool:
    root = Path(req["root"])
    lexical, target = _changeable_target(root, req["rel"], must_exist=False)
    if target.parent.is_dir():
        _sweep(target.parent)
    if target.is_dir():
        return False
    if target.exists():
        raise DrivePathRefused("a file with that name exists")
    _make_folders(target)
    return True


def _delete(req: dict) -> None:
    root = Path(req["root"])
    _lexical, target = _changeable_target(root, req["rel"], must_exist=True)
    _refuse_pointer(target.name)
    _sweep(target.parent)
    if target.is_dir():
        try:
            target.rmdir()  # empty folders only: never a recursive delete
        except OSError:
            raise DrivePathRefused("folder is not empty; delete its files first") from None
    elif target.is_file():
        target.unlink()
    else:
        raise DrivePathRefused("not a regular file or folder")


def _move(req: dict) -> None:
    root = Path(req["root"])
    _lexical, src = _changeable_target(root, req["rel"], must_exist=True)
    dlex, dest = _changeable_target(root, req["dest_rel"], must_exist=False)
    _refuse_pointer(src.name)
    _refuse_pointer(dest.name)
    _sweep(src.parent)
    if dest.exists() or dlex.exists():
        raise DrivePathRefused("destination exists; moves never replace anything")
    if src == dest or src in dest.parents:
        raise DrivePathRefused("cannot move a folder into itself")
    _make_folders(dest.parent)
    try:
        os.rename(src, dest)
    except OSError as e:  # e.g. between My Drive and a shared drive, if Drive refuses it
        raise DriveError(f"move failed: {e.strerror or type(e).__name__}") from None


if __name__ == "__main__":
    child_main(
        {
            "list": _list,
            "read": _read,
            "copy": _copy,
            "write": _write,
            "mkdir": _mkdir,
            "delete": _delete,
            "move": _move,
        },
        errors=(DriveError,),
    )
