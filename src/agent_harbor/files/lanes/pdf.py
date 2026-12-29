"""PDF lane, local step (FP section 5): `pdftotext -layout` on the staging copy.

- Pages = form feeds in pdftotext's output (one per page).
- Text PDF: on average at least TEXT_CHARS_PER_PAGE non-blank characters per page. Its text (cut to
  a budget) goes to Claude inside the untrusted-data fence; Claude never opens the file.
- Scanned PDF (little or no text, or pdftotext failed): the staged PDF itself goes to Claude, which
  reads it with the Read tool (the restricted session, Q11) and returns the transcription in `text`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.files.lanes import tools

PROCESSOR = "pdftotext"
VERSION = "1"
TEXT_CHARS_PER_PAGE = 200


@dataclass
class PdfOut:
    mode: str  # text | pdf
    pages: int | None
    text: str  # pdftotext output (may be empty)
    params: dict = field(default_factory=dict)


def run(src: Path, workdir: Path, runner: tools.Runner = tools.run) -> PdfOut:
    out_txt = workdir / "pdftotext.txt"
    binary = tools.pdftotext_bin()  # missing: every PDF is treated as scanned (Claude reads it)
    text = ""
    rc = None
    if binary is not None:
        size_mb = src.stat().st_size / (1024 * 1024)
        r = runner([binary, "-layout", "-enc", "UTF-8", str(src), str(out_txt)], 60 + 2 * size_mb)
        rc = r.rc
        if r.rc == 0 and out_txt.is_file():
            text = out_txt.read_text(encoding="utf-8", errors="replace")
    pages = text.count("\f") or None
    solid = len(re.sub(r"\s", "", text))
    is_text = bool(pages) and solid >= TEXT_CHARS_PER_PAGE * pages
    return PdfOut(
        mode="text" if is_text else "pdf",
        pages=pages,
        text=text.replace("\f", "\n\n") if is_text else "",
        params={"layout": True, "rc": rc, "chars": solid, "pages": pages, "binary": bool(binary)},
    )
