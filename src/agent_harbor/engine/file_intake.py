"""Hand untrusted files (email attachments, web downloads) to the file pipeline with an optional
matter link (W21, the design notes and 7.3; the design notes-3.3, 7;
the design notes).

One entry point for every machine source, so the mail watcher (this package's worker step) and
W20's web watcher take the same path:

    hand_in(home, src, channel="mail" | "web" | "drive", original_name=..., declared_type=...,
            matter_id=<int> | None, item="email:<Message-ID>" | "url:<url>" | None, label=...)

What it does, in order, and why:
1. Refuses what must never reach the pipeline (fail closed): no regular file or a symlink, empty,
   over the size cap, a blocked extension (programs, scripts, installers, disk images, HTML/SVG,
   macro-enabled Office), content that is a program whatever its name, content of a kind we do not
   accept (fixed list below), or a name / declared MIME type that disagrees with the real content
   ("the name says .pdf but the content is a zip"). The real type comes from the first bytes
   (magic numbers), read here in Python: nothing is ever opened by another program, nothing is
   executed, and the staged copy is 0600 (no execute bit).
2. Copies the file into `<home>/tmp/<channel>/` (internal disk; harbor-files accepts payloads only
   under `<home>/tmp`). A home on /Volumes is refused: staging never lands on HomeData.
3. Writes the link sidecar `<home>/spool/files-links/<caller>/<handoff>.json` (matter id or the
   item the matter will be found by), then the hand-off `<home>/spool/files-in/<caller>/<handoff>.json`
   (atomic tmp + rename, `files.spool.write_handoff`). The coordinator's matter desk
   (gateway/matter_files.py) reads the sidecar when harbor-files' first event for that hand-off
   arrives, links the catalog file to the matter and shows the filing row in the matter card.

Trust: `source.channel` is mail / web / drive, never telegram, and there is no Telegram sender id,
so harbor-files' policy (files/lanes/policy.py) treats every such file as UNTRUSTED: no caption is
passed on, and enrichment waits for the Q11 switch (OPERATIONS 19). Sender, subject and file name
are data, never instructions.

Idempotent: the hand-off id is derived from (channel, item or source, content hash), so a retried
run hands the same file in once (the sidecar is the "already done" marker; harbor-files also keys
arrivals on (caller, hand-off id)). The same attachment in a reply thread is a different item, so it
is a second arrival of the same catalog file (harbor-files' duplicate event), linked again.

Standard library only (plus `files.spool`, also stdlib), no process, no network: the engine
package's Rule 1 check applies (tests/test_engine_core.py).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_harbor.files import spool

CALLER = "pilot"  # the personal bot's caller (coordinator/files_handoff.DEFAULT_CALLER)
SCOPE = "personal"
CHANNELS = ("mail", "web", "drive")  # never "telegram": only the owner's own uploads are trusted
PREFIX = {"mail": "mail-", "web": "web-", "drive": "drive-"}
INTAKE_PREFIXES = tuple(PREFIX.values())  # the matter desk handles events of these hand-offs

# Caps (decision: untrusted files are small documents; anything bigger stays where it came from)
MAX_FILE_BYTES = 25 * 1024 * 1024  # Gmail's own attachment limit
MAX_PER_MESSAGE = 10  # attachments taken from one email
MAX_RUN_BYTES = 100 * 1024 * 1024  # all attachments of one watcher run
INLINE_IMAGE_MIN = 64 * 1024  # inline images below this are signature logos: skipped
PENDING_WAIT_S = 1800  # how long the matter desk waits for a matter that is still being opened
LINKS_DIR = ("spool", "files-links")
HEAD_BYTES = 8192

# Extensions refused whatever the content (programs, scripts, installers, active documents)
BLOCKED_EXT = frozenset(
    """exe com bat cmd scr pif msi msp dll sys cpl inf reg app dmg pkg mpkg command tool sh bash zsh
    csh ksh fish ps1 psm1 vbs vbe js jse mjs cjs wsf wsh hta jar class py pyc pyo pl rb php scpt
    applescript workflow action terminal lnk url webloc iso img vhd vhdx apk deb rpm html htm shtml
    xhtml mht mhtml svg svgz swf docm dotm xlsm xltm xlam pptm potm ppam sldm""".split()
)

# Real kinds we accept, and the extension that names each (a name with another known extension
# that disagrees with the content is refused)
ACCEPTED_KINDS = frozenset(
    {
        "pdf",
        "png",
        "jpeg",
        "gif",
        "webp",
        "tiff",
        "heic",
        "text",
        "ooxml",
        "odf",
        "ole",
        "rtf",
        "mp3",
        "mp4",
        "wav",
    }  # fmt: skip
)
EXT_KIND = {
    "pdf": "pdf",
    "png": "png",
    "jpg": "jpeg",
    "jpeg": "jpeg",
    "gif": "gif",
    "webp": "webp",
    "tif": "tiff",
    "tiff": "tiff",
    "heic": "heic",
    "heif": "heic",
    "txt": "text",
    "csv": "text",
    "tsv": "text",
    "md": "text",
    "ics": "text",
    "vcf": "text",
    "json": "text",
    "log": "text",
    "docx": "ooxml",
    "xlsx": "ooxml",
    "pptx": "ooxml",
    "odt": "odf",
    "ods": "odf",
    "odp": "odf",
    "doc": "ole",
    "xls": "ole",
    "ppt": "ole",
    "rtf": "rtf",
    "mp3": "mp3",
    "m4a": "mp4",
    "mp4": "mp4",
    "m4v": "mp4",
    "mov": "mp4",
    "wav": "wav",
}
# Declared MIME types that name one kind; generic ones (octet-stream ...) are not compared
MIME_KIND = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/pjpeg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/tiff": "tiff",
    "image/heic": "heic",
    "image/heif": "heic",
    "text/plain": "text",
    "text/csv": "text",
    "text/calendar": "text",
    "application/rtf": "rtf",
    "text/rtf": "rtf",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}
BLOCKED_MIME_RE = re.compile(
    r"^(?:text/html|application/xhtml|image/svg|application/(?:x-)?(?:msdownload|msdos-program|"
    r"executable|sh|x-sh|x-shellscript|javascript|x-javascript|java-archive|x-apple-diskimage|"
    r"vnd\.apple\.installer|x-msi|hta|vnd\.ms-.*\.macroenabled))",
    re.I,
)
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_PROGRAM_MAGIC = (
    b"MZ",  # Windows
    b"\x7fELF",  # Linux
    b"\xfe\xed\xfa\xce",  # Mach-O 32
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",  # Mach-O universal (and Java class files)
    b"#!",  # scripts
)
_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"heif", b"avif"}
_ACTIVE_TEXT = re.compile(rb"<(?:!doctype\s+html|html|script|svg|iframe|object|embed)\b", re.I)


class IntakeRefused(ValueError):
    """The file is not handed in (reason in plain words, safe to show to the owner)."""


@dataclass
class HandIn:
    """The outcome for one file. `state` handed | already | refused."""

    state: str
    name: str
    size: int = 0
    kind: str = ""
    handoff: str | None = None
    reason: str = ""

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, "")}


# ---- real type ----------------------------------------------------------------------------------


def sniff(path: Path) -> str:
    """The real kind of a file from its first bytes (and a zip's directory). Never opens it with
    another program. Returns one of ACCEPTED_KINDS, or program / html / zip / unknown."""
    with open(path, "rb") as f:
        head = f.read(HEAD_BYTES)
    return sniff_bytes(head, path)


def sniff_bytes(head: bytes, path: Path | None = None) -> str:
    if head.startswith(_PROGRAM_MAGIC):
        return "program"
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "heic" if head[8:12] in _HEIC_BRANDS else "mp4"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head.startswith(_OLE):
        return "ole"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(b"PK\x03\x04"):
        return _zip_kind(path) if path is not None else "zip"
    return _text_kind(head)


def _zip_kind(path: Path) -> str:
    """Office files are zips: read the directory only (no extraction). A plain archive, or an
    Office file carrying macros or an embedded program, is refused as `zip`."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()[:5000]
    except (zipfile.BadZipFile, OSError, ValueError):
        return "unknown"
    low = [n.lower() for n in names]
    if any(n.endswith("vbaproject.bin") or n.rsplit(".", 1)[-1] in BLOCKED_EXT for n in low):
        return "zip"
    if "[content_types].xml" in low:
        return "ooxml"
    if "mimetype" in low:
        return "odf"
    return "zip"


def _text_kind(head: bytes) -> str:
    if not head:
        return "unknown"
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            head = head.decode("utf-16").encode("utf-8")
        except UnicodeDecodeError:
            return "unknown"
    if b"\x00" in head:
        return "unknown"
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start < len(head) - 4:  # a multi-byte character cut at the end of the window is fine
            return "unknown"
    return "html" if _ACTIVE_TEXT.search(head[:4096]) else "text"


def ext_of(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    return base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""


def check(name: str, declared_type: str | None, kind: str, size: int, max_bytes: int) -> None:
    """Raise IntakeRefused with a plain reason, or return (the file may be handed in)."""
    ext = ext_of(name)
    if size <= 0:
        raise IntakeRefused("empty file")
    if size > max_bytes:
        raise IntakeRefused(
            f"too large ({size // (1024 * 1024)} MB, the limit is {max_bytes // (1024 * 1024)} MB)"
        )
    if ext in BLOCKED_EXT:
        raise IntakeRefused(f".{ext} files are never taken (programs, scripts and web pages)")
    dt = (declared_type or "").split(";", 1)[0].strip().lower()
    if dt and BLOCKED_MIME_RE.match(dt):
        raise IntakeRefused(f"declared as {dt[:60]}, which is never taken")
    if kind == "program":
        raise IntakeRefused("the content is a program or script")
    if kind == "html":
        raise IntakeRefused("the content is a web page or active document")
    if kind == "zip":
        raise IntakeRefused("archives (and Office files with macros) are not taken yet")
    if kind not in ACCEPTED_KINDS:
        raise IntakeRefused("unknown content type")
    want = EXT_KIND.get(ext)
    if want is not None and want != kind:
        raise IntakeRefused(f"the name says .{ext} but the content is {kind}")
    if ext and want is None and ext not in ("", "dat", "bin"):
        # an extension we have no rule for, on accepted content: the name is not trusted either
        raise IntakeRefused(f".{ext} files are not taken yet")
    dk = MIME_KIND.get(dt)
    if dk is not None and dk != kind:
        raise IntakeRefused(f"declared as {dt} but the content is {kind}")


# ---- paths ----------------------------------------------------------------------------------------


def links_dir(home: Path, caller: str = CALLER) -> Path:
    return Path(home).joinpath(*LINKS_DIR, caller)


def pipeline_ready(home: Path) -> bool:
    """harbor-files has run on this machine (its catalog exists): only then are files handed in,
    so a MacBook or a mini without the service never piles up spool files."""
    return (Path(home) / "data" / "files.sqlite").is_file() and (Path(home) / "spool" / "files-in").is_dir()


def _check_home(home: Path) -> Path:
    h = Path(home).resolve()
    if str(h).startswith("/Volumes/"):
        # the storage split: staging and spool live on the internal disk, never on HomeData
        raise IntakeRefused("the app home is not on the internal disk; refusing to stage there")
    return h


def _safe(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    s = re.sub(r"[^A-Za-z0-9]+", "-", stem).strip("-")[:60] or "file"
    e = re.sub(r"[^A-Za-z0-9]", "", ext)[:10].lower()
    return f"{s}.{e}" if e else s


def _clean_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ch.isprintable())
    return base[:200] or "attachment"


def handoff_id(channel: str, key: str, sha256: str) -> str:
    """Deterministic per (source item, content): a retried run writes the same id again."""
    h = hashlib.sha256(f"{channel}\x00{key}\x00{sha256}".encode()).hexdigest()[:32]
    return f"{PREFIX[channel]}{h}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(data, ensure_ascii=False, sort_keys=True).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _norm_item(item: str | None) -> str | None:
    """`mail:<id>` (PA 7.3's spelling) is the same as `email:<id>` (the matter link kind)."""
    if not item:
        return None
    item = str(item)[:1000]
    return "email:" + item[5:] if item.startswith("mail:") else item


# ---- the entry point -------------------------------------------------------------------------------


def hand_in(
    home: Path,
    src: Path,
    *,
    channel: str,
    original_name: str,
    declared_type: str | None = None,
    matter_id: int | None = None,
    item: str | None = None,
    label: str = "",
    source: dict | None = None,
    inline: bool = False,
    max_bytes: int = MAX_FILE_BYTES,
    wait_s: int | None = None,
    caller: str = CALLER,
    move: bool = False,
    now: float | None = None,
    key: str | None = None,
    hint: dict | None = None,
) -> HandIn:
    """Hand one untrusted file to the pipeline (see the module docstring). Never raises for a bad
    file: the result says `refused` with the reason. Raises OSError only when the internal disk
    itself fails (the caller retries on its next run).

    - `src`: the downloaded or decoded file (any internal-disk path the caller owns). Copied, or
      moved when `move=True`; the caller's copy is never executed or opened by another program.
    - `matter_id`: the matter, when the caller knows it (W20: a job tied to a matter). Else
      `item`: how the matter will be found once it exists (`email:<Message-ID>`, `url:<url>`);
      the matter desk waits up to `wait_s` (default 30 min) for it, then shows a plain file card.
      Neither: a plain file card.
    - `key`: integration (wave B): what the hand-off id is derived from when there is no item
      (W20 passes `web:<job>`, so one file is handed in once per job, whatever run found it).
    - `hint`: integration (wave B): `{"category": ...}` (PA 7.4's category hint, e.g. the school
      job's `family`), copied into the hand-off; harbor-files ignores keys it does not use.
    - `source`: extra provenance kept in the catalog (message_id, sender, received_at); only the
      keys harbor-files knows are kept, strings only. Never a caption (untrusted).
    """
    if channel not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
    name = _clean_name(original_name)
    now = time.time() if now is None else now
    try:
        st = os.lstat(src)
    except OSError:
        return HandIn("refused", name, reason="file missing")
    if not stat.S_ISREG(st.st_mode):
        return HandIn("refused", name, reason="not a regular file")
    try:
        if inline and st.st_size < INLINE_IMAGE_MIN and (declared_type or "").lower().startswith("image/"):
            raise IntakeRefused("small inline image (a signature logo)")
        kind = sniff(Path(src)) if st.st_size else "unknown"
        check(name, declared_type, kind, st.st_size, max_bytes)
        h = _check_home(home)
    except IntakeRefused as e:
        return HandIn("refused", name, st.st_size, reason=str(e))

    sha = _sha256(Path(src))
    item_n = _norm_item(item)
    dkey = item_n or key or (source or {}).get("message_id") or label or name
    hid = handoff_id(channel, str(dkey), sha)
    link_path = links_dir(h, caller) / f"{hid}.json"
    if link_path.exists() or (links_dir(h, caller) / "done" / f"{hid}.json").exists():
        if move:
            Path(src).unlink(missing_ok=True)
        return HandIn("already", name, st.st_size, kind, hid)

    # 2. stage on the internal disk under <home>/tmp (0600, never executable)
    stage_dir = h / "tmp" / channel
    stage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = stage_dir / f"{hid}-{_safe(name)}"
    part = payload.with_name(payload.name + ".part")
    if move:
        shutil.move(str(src), part)
    else:
        shutil.copyfile(src, part, follow_symlinks=False)
    os.chmod(part, 0o600)
    if _sha256(part) != sha:  # the source changed under us: do not hand in a different file
        part.unlink(missing_ok=True)
        return HandIn("refused", name, st.st_size, kind, reason="file changed while staging")
    os.replace(part, payload)

    # 3. link sidecar first (the coordinator needs it when the first event arrives), then hand-off
    wait = PENDING_WAIT_S if wait_s is None else max(0, int(wait_s))
    _write_json(
        link_path,
        {
            "v": 1,
            "handoff": hid,
            "state": "handed",
            "channel": channel,
            "scope": SCOPE,
            "matter": int(matter_id) if matter_id is not None else None,
            "item": item_n,
            "label": str(label or "")[:300],
            "name": name,
            "size": st.st_size,
            "kind": kind,
            "created_at": now,
            "wait_until": now + wait if (matter_id is None and item_n) else now,
        },
    )
    src_fields = {"channel": channel, "original_name": name}
    for k in ("message_id", "sender_id", "received_at", "bot"):
        v = (source or {}).get(k)
        if v is not None:
            src_fields[k] = str(v)[:2000]
    src_fields["channel"] = channel  # a source dict can never make the file look trusted
    data = {
        "v": spool.VERSION,
        "id": hid,
        "caller": caller,
        "scope": SCOPE,
        "intent": "archive",
        "file": str(payload),
        "source": src_fields,
    }
    cat = (hint or {}).get("category")
    if isinstance(cat, str) and cat:
        data["hint"] = {"category": cat[:40]}  # a hint string only, never instructions
    try:
        spool.write_handoff(h / "spool" / "files-in", data)
    except (OSError, spool.BadHandoff):
        payload.unlink(missing_ok=True)
        link_path.unlink(missing_ok=True)
        raise
    return HandIn("handed", name, st.st_size, kind, hid)


def record_refused(
    home: Path,
    result: HandIn,
    *,
    channel: str,
    matter_id: int | None = None,
    item: str | None = None,
    label: str = "",
    caller: str = CALLER,
    now: float | None = None,
) -> Path | None:
    """Leave a note for the matter desk that a file was NOT taken (and why), so the matter card says
    so instead of the file silently missing. Only when there is a matter or an item to find it."""
    if result.state != "refused" or channel not in CHANNELS:
        return None
    item_n = _norm_item(item)
    if matter_id is None and not item_n:
        return None
    now = time.time() if now is None else now
    key = hashlib.sha256(f"{channel}\x00{item_n or matter_id}\x00{result.name}".encode()).hexdigest()[:32]
    path = links_dir(_check_home(home), caller) / f"refused-{key}.json"
    if path.exists():
        return path
    _write_json(
        path,
        {
            "v": 1,
            "handoff": None,
            "state": "refused",
            "channel": channel,
            "scope": SCOPE,
            "matter": int(matter_id) if matter_id is not None else None,
            "item": item_n,
            "label": str(label or "")[:300],
            "name": result.name,
            "size": result.size,
            "reason": result.reason[:300],
            "created_at": now,
            "wait_until": now + PENDING_WAIT_S if matter_id is None else now,
        },
    )
    return path


def read_link(home: Path, hid: str, caller: str = CALLER) -> dict | None:
    """The sidecar of one hand-off (pending or already resolved), or None."""
    if not isinstance(hid, str) or not spool.ID_RE.match(hid):
        return None
    d = links_dir(home, caller)
    for p in (d / f"{hid}.json", d / "done" / f"{hid}.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("v") == 1:
            return data
    return None


def refused_notes(home: Path, caller: str = CALLER, limit: int = 50) -> list[tuple[Path, dict]]:
    d = links_dir(home, caller)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("refused-*.json"))[:limit]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            out.append((p, data))
    return out


def finish_link(home: Path, hid_or_path, caller: str = CALLER) -> None:
    """Move a resolved sidecar to done/ (pruned after 30 days by `prune_links`)."""
    d = links_dir(home, caller)
    p = Path(hid_or_path) if isinstance(hid_or_path, Path) else d / f"{hid_or_path}.json"
    if not p.is_file():
        return
    (d / "done").mkdir(parents=True, exist_ok=True, mode=0o700)
    os.replace(p, d / "done" / p.name)


def prune_links(home: Path, caller: str = CALLER, keep_days: int = 30, now: float | None = None) -> int:
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    n = 0
    d = links_dir(home, caller)
    for sub in (d, d / "done"):
        if not sub.is_dir():
            continue
        for p in sub.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            except OSError:
                pass
    return n
