"""Office lane, local step (W19, FP section 5). Stock macOS tools and the standard library only.

By the real format (more.py decides it from the content, not the name):
- doc, docx, odt, rtf: `textutil -convert txt -format <fmt> -noload -nostore` (the format is forced,
  so a renamed HTML file is never rendered; `-noload` loads no linked resources). A docx that
  textutil cannot read falls back to the standard-library reader below.
- pptx: slide text from `ppt/slides/slideN.xml` (`a:t` runs), in slide-number order.
- iWork (pages, numbers, key): the `preview.jpg` the app stores inside the package -> image.
- Formats with no text reader here (xls, ppt, odp, ods, a document with no text): one QuickLook
  thumbnail (`qlmanage -t`) -> image. qlmanage can hang on malformed input; tools.run kills its
  whole process group at the timeout and the file is then cataloged only.
Text goes to Claude inside the untrusted fence (mode text); an image goes as the one file the
restricted session may Read (mode image).
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.files.lanes import tools, zipxml

PROCESSOR = "harbor-office"
VERSION = "1"
TEXTUTIL_FORMATS = ("doc", "docx", "odt", "rtf")
MAX_SLIDES = 300
MAX_TEXT = 400_000  # characters kept from any extractor
MAX_PREVIEW_BYTES = 20 * 1024 * 1024
PREVIEW_SIDE = 1600
MIN_TEXT = 8  # fewer non-blank characters than this: treat as "no text", try a preview image
DEADLINE_S = 45.0


@dataclass
class OfficeOut:
    mode: str  # text | image | none
    text: str = ""
    input: Path | None = None
    params: dict = field(default_factory=dict)


def _solid(t: str) -> int:
    return len(re.sub(r"\s", "", t))


def textutil(src: Path, fmt: str, workdir: Path, runner: tools.Runner) -> tuple[str, int]:
    out = workdir / "office.txt"
    size_mb = src.stat().st_size / (1024 * 1024)
    r = runner(
        [
            tools.TEXTUTIL,
            "-convert",
            "txt",
            "-format",
            fmt,
            "-noload",
            "-nostore",
            "-encoding",
            "UTF-8",
            "-output",
            str(out),
            str(src),
        ],
        60 + 2 * size_mb,
    )
    if r.rc != 0 or not out.is_file():
        return "", r.rc
    return out.read_text(encoding="utf-8", errors="replace")[:MAX_TEXT], r.rc


def _ooxml_text(src: Path, parts: list[str], para: str, run_text: str, deadline: float) -> str:
    """Text of the given parts: `run_text` elements joined, a newline after each `para`."""
    out: list[str] = []
    st = {"grab": False, "n": 0}

    def start(n, a):
        if n == run_text:
            st["grab"] = True
        elif n == "tab":
            out.append("\t")

    def end(n):
        if n == run_text:
            st["grab"] = False
        elif n == para:
            out.append("\n")

    def text(t):
        if st["grab"]:
            out.append(t)
            st["n"] += len(t)
            if st["n"] > MAX_TEXT:
                raise zipxml.Stop

    with zipxml.open_zip(src) as zf:
        names = set(zf.namelist())
        for i, part in enumerate(parts):
            if part not in names:
                continue
            if len(parts) > 1:
                out.append(f"\n--- slide {i + 1} ---\n")
            if not zipxml.parse(zipxml.chunks(zf, part), start, end, text, deadline):
                break
    return "".join(out)[:MAX_TEXT]


def docx_text(src: Path, deadline: float) -> str:
    return _ooxml_text(src, ["word/document.xml"], "p", "t", deadline)


def pptx_text(src: Path, deadline: float) -> tuple[str, int]:
    with zipxml.open_zip(src) as zf:
        nums = sorted(
            int(m.group(1))
            for n in zf.namelist()
            if (m := re.fullmatch(r"ppt/slides/slide(\d{1,4})\.xml", n))
        )[:MAX_SLIDES]
    parts = [f"ppt/slides/slide{n}.xml" for n in nums]
    return _ooxml_text(src, parts, "p", "t", deadline), len(nums)


def iwork_preview(src: Path, workdir: Path) -> Path | None:
    """The JPEG preview Pages/Numbers/Keynote store in the package (read by exact name only)."""
    try:
        with zipxml.open_zip(src) as zf:
            names = set(zf.namelist())
            for name in ("preview.jpg", "QuickLook/Thumbnail.jpg"):
                if name in names:
                    data = zipxml.read(zf, name, MAX_PREVIEW_BYTES)
                    if data[:3] == b"\xff\xd8\xff":
                        dest = workdir / "preview.jpg"
                        dest.write_bytes(data)
                        return dest
    except zipxml.BadContainer:
        return None
    return None


def quicklook(src: Path, workdir: Path, runner: tools.Runner, timeout: float = 30) -> Path | None:
    """One QuickLook thumbnail (PNG) of the staged file, or None."""
    outdir = workdir / "ql"
    shutil.rmtree(outdir, ignore_errors=True)
    outdir.mkdir(mode=0o700)
    r = runner([tools.QLMANAGE, "-t", "-s", str(PREVIEW_SIDE), "-o", str(outdir), str(src)], timeout)
    if r.rc != 0:
        return None
    pngs = sorted(p for p in outdir.glob("*.png") if p.is_file() and not p.is_symlink())
    if not pngs or pngs[0].stat().st_size > MAX_PREVIEW_BYTES:
        return None
    dest = workdir / "preview.png"
    pngs[0].replace(dest)
    return dest


def run(src: Path, fmt: str, workdir: Path, runner: tools.Runner = tools.run) -> OfficeOut:
    """fmt: doc | docx | odt | rtf | pptx | iwork | preview (decided from the content by more.py)."""
    deadline = time.monotonic() + DEADLINE_S
    params: dict = {"format": fmt}
    text = ""
    try:
        if fmt in TEXTUTIL_FORMATS:
            text, rc = textutil(src, fmt, workdir, runner)
            params["textutil_rc"] = rc
            if fmt == "docx" and _solid(text) < MIN_TEXT:
                text = docx_text(src, deadline)
                params["fallback"] = "stdlib-docx"
        elif fmt == "pptx":
            text, params["slides"] = pptx_text(src, deadline)
    except zipxml.BadContainer as e:
        params["error"] = str(e)[:200]
        text = ""
    params["chars"] = _solid(text)
    if _solid(text) >= MIN_TEXT:
        head = f"[Text extracted from a {fmt} document]\n\n"
        return OfficeOut("text", head + text.strip() + "\n", None, params)
    # no usable text: a picture of the first page/slide, if we can get one cheaply
    img = iwork_preview(src, workdir) if fmt == "iwork" else None
    if img is None:
        img = quicklook(src, workdir, runner)
        params["preview"] = "qlmanage" if img is not None else "none"
    else:
        params["preview"] = "iwork"
    return OfficeOut("image" if img is not None else "none", "", img, params)
