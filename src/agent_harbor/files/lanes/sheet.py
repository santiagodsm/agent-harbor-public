"""Spreadsheet lane, local step (W19, FP section 5): sheets, columns, inferred types, row count and a
short preview, standard library only (no openpyxl: the design listed it, the night rules say no new
heavy dependency, and the OOXML parts are simple enough to stream with expat).

- CSV / TSV: `csv` with a sniffed delimiter, UTF-8 (BOM ok) or else cp1252.
- XLSX / XLSM: workbook.xml + its rels for sheet names and order, sharedStrings, then each sheet
  streamed row by row. Formulas are never evaluated (the cached value is read), macros never run.
- Everything else that is a spreadsheet (xls, ods, numbers) is not parsed here: the office module
  sends a preview image instead (more.py decides).

Output for Claude: a plain description (sheets, columns with types, the first PREVIEW_ROWS rows),
cut to the text budget by the worker. Output for the catalog: the same text (searchable) and a
`schema` (structure only: names, types, counts, no cell values) for the `.schema.json` sidecar.
Limits: MAX_SHEETS sheets, MAX_ROWS rows counted per sheet, a deadline for the whole file.
Known gap: Excel dates are numbers plus a cell style; styles are not read, so a date column in an
xlsx shows as `number` (CSV dates are recognised from their text).
"""

from __future__ import annotations

import csv
import re
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from agent_harbor.files.lanes import zipxml

PROCESSOR = "harbor-sheet"
VERSION = "1"
MAX_SHEETS = 20
MAX_ROWS = 200_000  # rows counted per sheet; beyond this the count says "at least"
PREVIEW_ROWS = 10  # data rows shown to Claude (plus the header)
TYPE_ROWS = 200  # rows used to infer column types
MAX_COLS = 60
MAX_CELL = 60  # characters of a cell in the preview
MAX_SHARED = 100_000  # shared strings kept (each cut to MAX_CELL * 4)
DEADLINE_S = 45.0
CSV_SAMPLE = 64 * 1024

_NUM_RE = re.compile(
    r"^[-+(]?\s*[$€£¥]?\s*-?\d{1,3}(?:[,\s]\d{3})*(?:\.\d+)?\)?%?$"  # 1,234.50  ($12)  -3%
    r"|^[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?%?$"  # 1234  .5  1e3
    r"|^[-+]?[$€£¥]?\s*\d{1,3}(?:[.\s]\d{3})*,\d+%?$"  # decimal comma: 1.234,50  10,5
)
_DATE_RE = re.compile(
    r"^\d{4}-\d{1,2}-\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$|^\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}$"
)
_BOOL = {"true", "false", "yes", "no", "si", "sí", "verdadero", "falso"}


@dataclass
class Sheet:
    name: str
    rows: int = 0  # non-empty rows, header included
    truncated: bool = False
    head: list[list[str]] = field(default_factory=list)  # first TYPE_ROWS + 1 rows


@dataclass
class SheetOut:
    ok: bool
    format: str  # csv | tsv | xlsx
    text: str = ""
    schema: dict | None = None
    error: str | None = None
    params: dict = field(default_factory=dict)


# ---- type inference and the description ---------------------------------------------------------


def cell_type(v: str) -> str:
    s = v.strip()
    if not s:
        return "empty"
    if _DATE_RE.match(s):
        return "date"
    if _NUM_RE.match(s):
        return "number"
    if s.lower() in _BOOL:
        return "bool"
    return "text"


def column_type(values: list[str]) -> str:
    kinds = {cell_type(v) for v in values} - {"empty"}
    if not kinds:
        return "empty"
    return kinds.pop() if len(kinds) == 1 else "text"


def _has_header(rows: list[list[str]]) -> bool:
    """First row is a header when it is all text and some column below it is not text."""
    if len(rows) < 2:
        return bool(rows) and all(cell_type(c) in ("text", "empty") for c in rows[0])
    first = rows[0]
    if not any(c.strip() for c in first) or not all(cell_type(c) in ("text", "empty") for c in first):
        return False
    below = rows[1 : TYPE_ROWS + 1]
    typed_below = any(
        column_type([r[i] if i < len(r) else "" for r in below]) != "text" for i in range(len(first))
    )
    filled = [c.strip().lower() for c in first if c.strip()]
    return typed_below or len(set(filled)) == len(filled)


def _col_name(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(v: str) -> str:
    v = re.sub(r"\s+", " ", v).strip().replace("|", "/")
    return v if len(v) <= MAX_CELL else v[: MAX_CELL - 1] + "…"


def describe(fmt: str, original_name: str, sheets: list[Sheet]) -> tuple[str, dict]:
    """(text for Claude and search, schema without cell values)."""
    lines = [f"Spreadsheet ({fmt}) named {original_name!r} with {len(sheets)} sheet(s)."]
    schema = {"format": fmt, "sheets": []}
    for sh in sheets:
        rows = [r[:MAX_COLS] for r in sh.head]
        ncols = max((len(r) for r in rows), default=0)
        rows = [r + [""] * (ncols - len(r)) for r in rows]
        header = _has_header(rows)
        names = (
            [(c.strip() or _col_name(i)) for i, c in enumerate(rows[0])]
            if header and rows
            else [_col_name(i) for i in range(ncols)]
        )
        body = rows[1:] if header else rows
        types = [column_type([r[i] for r in body[:TYPE_ROWS]]) for i in range(ncols)]
        data_rows = max(0, sh.rows - (1 if header else 0))
        count = f"at least {data_rows}" if sh.truncated else str(data_rows)
        lines.append("")
        lines.append(f"Sheet {sh.name!r}: {count} data rows, {ncols} columns.")
        if ncols:
            lines.append(
                "Columns: " + ", ".join(f"{_cell(n)} ({t})" for n, t in zip(names, types, strict=True))
            )
            lines.append("First rows:")
            if header:
                lines.append(" | ".join(_cell(n) for n in names))
            for r in body[:PREVIEW_ROWS]:
                lines.append(" | ".join(_cell(c) for c in r))
        schema["sheets"].append(
            {
                "name": sh.name[:100],
                "rows": data_rows,
                "rows_truncated": sh.truncated,
                "header": header,
                "columns": [{"name": _cell(n), "type": t} for n, t in zip(names, types, strict=True)],
            }
        )
    return "\n".join(lines) + "\n", schema


# ---- CSV ----------------------------------------------------------------------------------------


def _decode(sample: bytes) -> str:
    try:
        sample.decode("utf-8-sig")
        return "utf-8-sig"
    except UnicodeDecodeError as e:
        # a multi-byte char cut at the end of the sample is still UTF-8
        if e.start >= len(sample) - 3:
            return "utf-8-sig"
        return "cp1252"


def read_csv(src: Path, ext: str, original_name: str, deadline: float) -> SheetOut:
    fmt = "tsv" if ext == "tsv" else "csv"
    try:
        with open(src, "rb") as f:
            sample = f.read(CSV_SAMPLE)
    except OSError as e:
        return SheetOut(False, fmt, error=str(e))
    enc = _decode(sample)
    text_sample = sample.decode(enc, errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text_sample, delimiters=",;\t|")
        delim = dialect.delimiter
    except csv.Error:
        delim = "\t" if fmt == "tsv" else ","
    sh = Sheet(name=PurePosixPath(original_name).stem[:100] or "data")
    try:
        with open(src, encoding=enc, errors="replace", newline="") as f:
            for i, row in enumerate(csv.reader(f, delimiter=delim)):
                if i % 2000 == 0 and time.monotonic() > deadline:
                    sh.truncated = True
                    break
                if not any(c.strip() for c in row):
                    continue
                sh.rows += 1
                if len(sh.head) <= TYPE_ROWS:
                    sh.head.append([c[: MAX_CELL * 4] for c in row[:MAX_COLS]])
                if sh.rows >= MAX_ROWS:
                    sh.truncated = True
                    break
    except (csv.Error, OSError) as e:  # a field over the csv limit, a NUL byte: keep what we have
        sh.truncated = True
        if not sh.head:
            return SheetOut(False, fmt, error=f"unreadable CSV: {e}")
    text, schema = describe(fmt, original_name, [sh])
    return SheetOut(True, fmt, text, schema, params={"delimiter": delim, "encoding": enc})


# ---- XLSX ---------------------------------------------------------------------------------------


def _col_index(ref: str) -> int | None:
    m = re.match(r"^([A-Z]{1,3})\d*$", ref or "")
    if not m:
        return None
    n = 0
    for ch in m.group(1):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _shared_strings(zf, deadline: float) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    out: list[str] = []
    st = {"in_si": False, "in_t": False, "buf": []}

    def start(n, a):
        if n == "si":
            st["in_si"], st["buf"] = True, []
        elif n == "t" and st["in_si"]:
            st["in_t"] = True
        elif n in ("rPh",):  # phonetic runs are not the cell text
            st["in_si"] = "rph"

    def end(n):
        if n == "t":
            st["in_t"] = False
        elif n == "rPh":
            st["in_si"] = True
        elif n == "si":
            out.append("".join(st["buf"])[: MAX_CELL * 4])
            st["in_si"] = False
            if len(out) >= MAX_SHARED:
                raise zipxml.Stop

    def text(t):
        if st["in_t"] and st["in_si"] is True:
            st["buf"].append(t)

    zipxml.parse(zipxml.chunks(zf, "xl/sharedStrings.xml"), start, end, text, deadline)
    return out


def _sheet_list(zf, deadline: float) -> list[tuple[str, str]]:
    """[(sheet name, part path)] in workbook order."""
    sheets: list[tuple[str, str]] = []
    rels: dict[str, str] = {}

    def wb_start(n, a):
        if n == "sheet" and len(sheets) < MAX_SHEETS:
            sheets.append((a.get("name") or f"Sheet{len(sheets) + 1}", a.get("id") or ""))

    zipxml.parse(zipxml.read(zf, "xl/workbook.xml", 8 * 1024 * 1024), wb_start, deadline=deadline)

    def rel_start(n, a):
        if n == "Relationship" and a.get("Id") and a.get("Target"):
            rels[a["Id"]] = a["Target"]

    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rels_xml = zipxml.read(zf, "xl/_rels/workbook.xml.rels", 4 * 1024 * 1024)
        zipxml.parse(rels_xml, rel_start, deadline=deadline)
    out = []
    for i, (name, rid) in enumerate(sheets):
        target = rels.get(rid) or f"worksheets/sheet{i + 1}.xml"
        # Target is relative to xl/ or absolute from the package root; never leaves the zip anyway
        path = target.lstrip("/") if target.startswith("/") else str(PurePosixPath("xl") / target)
        out.append((name, path))
    return out


def _read_sheet(zf, name: str, part: str, shared: list[str], deadline: float) -> Sheet:
    sh = Sheet(name=name[:100])
    if part not in zf.namelist():
        return sh
    st: dict = {"row": None, "col": 0, "ctype": None, "buf": [], "grab": False}

    def start(n, a):
        if n == "row":
            st["row"], st["col"] = {}, 0
        elif n == "c" and st["row"] is not None:
            idx = _col_index(a.get("r", ""))
            st["col"] = idx if idx is not None else st["col"]
            st["ctype"], st["buf"] = a.get("t"), []
        elif n in ("v", "t") and st["row"] is not None:
            st["grab"] = True

    def end(n):
        if n in ("v", "t"):
            st["grab"] = False
        elif n == "c" and st["row"] is not None:
            raw = "".join(st["buf"])
            if st["ctype"] == "s":
                try:
                    raw = shared[int(raw)]
                except (ValueError, IndexError):
                    raw = ""
            elif st["ctype"] == "b":
                raw = "TRUE" if raw.strip() == "1" else "FALSE"
            if raw and st["col"] < MAX_COLS:
                st["row"][st["col"]] = raw[: MAX_CELL * 4]
            st["col"] += 1
        elif n == "row" and st["row"] is not None:
            row = st["row"]
            st["row"] = None
            if row:
                sh.rows += 1
                if len(sh.head) <= TYPE_ROWS:
                    width = max(row) + 1
                    sh.head.append([row.get(i, "") for i in range(width)])
                if sh.rows >= MAX_ROWS:
                    sh.truncated = True
                    raise zipxml.Stop

    def text(t):
        if st["grab"]:
            st["buf"].append(t)

    if not zipxml.parse(zipxml.chunks(zf, part), start, end, text, deadline):
        sh.truncated = True
    return sh


def read_xlsx(src: Path, original_name: str, deadline: float) -> SheetOut:
    try:
        zf = zipxml.open_zip(src)
    except zipxml.BadContainer as e:
        return SheetOut(False, "xlsx", error=str(e))
    try:
        with zf:
            if "xl/workbook.xml" not in zf.namelist():
                return SheetOut(False, "xlsx", error="no xl/workbook.xml")
            shared = _shared_strings(zf, deadline)
            sheets = [_read_sheet(zf, n, part, shared, deadline) for n, part in _sheet_list(zf, deadline)]
            macros = any(n.lower().endswith("vbaproject.bin") for n in zf.namelist())
    except zipxml.BadContainer as e:
        return SheetOut(False, "xlsx", error=str(e))
    if not sheets:
        return SheetOut(False, "xlsx", error="no sheets")
    text, schema = describe("xlsx", original_name, sheets)
    return SheetOut(True, "xlsx", text, schema, params={"shared_strings": len(shared), "macros": macros})


def run(src: Path, fmt: str, original_name: str) -> SheetOut:
    """fmt: csv | tsv | xlsx (decided from the content by more.py)."""
    deadline = time.monotonic() + DEADLINE_S
    if fmt == "xlsx":
        out = read_xlsx(src, original_name, deadline)
    else:
        out = read_csv(src, fmt, original_name, deadline)
    out.params = dict(out.params, format=fmt, ok=out.ok, error=out.error)
    return out
