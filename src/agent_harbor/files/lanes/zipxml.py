"""Reading zip-based documents safely with the standard library (W19: xlsx, docx, pptx, iWork).

Untrusted input, so everything is bounded and nothing is ever extracted to disk by name:
- Zip: at most MAX_ENTRIES entries and MAX_TOTAL_BYTES uncompressed in all, no single part over
  its own cap, and a compression-ratio check (zip bomb). Parts are read by exact name only.
- XML: streamed with expat (no tree in memory). Any DOCTYPE or ENTITY declaration is refused
  (OOXML never has one), so entity expansion and external entities cannot happen.
- Callers pass a deadline (monotonic seconds); long parses stop with `truncated`.
"""

from __future__ import annotations

import time
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from xml.parsers import expat

MAX_ENTRIES = 10_000
MAX_TOTAL_BYTES = 1024 * 1024 * 1024  # 1 GB uncompressed in all (we never read most of it)
MAX_PART_BYTES = 128 * 1024 * 1024  # one XML part
MAX_RATIO = 400  # uncompressed / compressed for parts over 1 MB: a bomb, not a document
CHUNK = 64 * 1024


class BadContainer(ValueError):
    """Not a readable document of the expected kind (the lane falls back or catalogs only)."""


class Stop(Exception):
    """Raised by a handler to end a streaming parse early (enough rows, deadline)."""


def is_zip(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"PK\x03\x04"
    except OSError:
        return False


def open_zip(path: Path) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError) as e:
        raise BadContainer(f"not a readable zip: {e}") from e
    infos = zf.infolist()
    if len(infos) > MAX_ENTRIES:
        zf.close()
        raise BadContainer("too many entries in the zip")
    if sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
        zf.close()
        raise BadContainer("zip too large when uncompressed")
    return zf


def _info(zf: zipfile.ZipFile, name: str, max_bytes: int) -> zipfile.ZipInfo:
    try:
        info = zf.getinfo(name)
    except KeyError as e:
        raise BadContainer(f"missing part {name}") from e
    if info.flag_bits & 0x1:
        raise BadContainer("encrypted part")
    if info.file_size > max_bytes:
        raise BadContainer(f"part {name} too large")
    if info.file_size > 1024 * 1024 and info.file_size > MAX_RATIO * max(1, info.compress_size):
        raise BadContainer(f"part {name} compresses suspiciously well")
    return info


def chunks(zf: zipfile.ZipFile, name: str, max_bytes: int = MAX_PART_BYTES) -> Iterator[bytes]:
    """The part's bytes in chunks. zipfile stops at the declared size, and that size is capped."""
    info = _info(zf, name, max_bytes)
    seen = 0
    try:
        with zf.open(info) as f:
            while True:
                b = f.read(CHUNK)
                if not b:
                    return
                seen += len(b)
                if seen > max_bytes:
                    raise BadContainer(f"part {name} larger than declared")
                yield b
    except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError, RuntimeError) as e:
        raise BadContainer(f"unreadable part {name}: {e}") from e


def read(zf: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    return b"".join(chunks(zf, name, max_bytes))


def local(name: str) -> str:
    """`{uri}row` / `uri}row` / `x:row` -> `row`."""
    return name.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def parse(
    data: Iterator[bytes] | bytes,
    start: Callable[[str, dict], None] | None = None,
    end: Callable[[str], None] | None = None,
    text: Callable[[str], None] | None = None,
    deadline: float | None = None,
) -> bool:
    """Stream XML through expat with local names. Returns False if a handler raised Stop
    or the deadline passed (the caller marks its result truncated), True when parsed to the end."""
    p = expat.ParserCreate(namespace_separator="}")
    p.buffer_text = True

    def refuse(*_a):
        raise BadContainer("XML with a DTD or entity declaration refused")

    p.StartDoctypeDeclHandler = refuse
    p.EntityDeclHandler = refuse
    p.ExternalEntityRefHandler = refuse
    if start is not None:
        p.StartElementHandler = lambda n, a: start(local(n), {local(k): v for k, v in a.items()})
    if end is not None:
        p.EndElementHandler = lambda n: end(local(n))
    if text is not None:
        p.CharacterDataHandler = text
    it = iter([data]) if isinstance(data, bytes) else data
    try:
        for b in it:
            if deadline is not None and time.monotonic() > deadline:
                return False
            p.Parse(b, False)
        p.Parse(b"", True)
    except Stop:
        return False
    except expat.ExpatError as e:
        raise BadContainer(f"bad XML: {e}") from e
    finally:
        close = getattr(it, "close", None)
        if close is not None:
            close()  # releases the zip member when we stopped early
    return True
