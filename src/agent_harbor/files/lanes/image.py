"""Image lane, local step (FP section 5): metadata with `sips`/`mdls`, and a JPEG copy for Claude.

All on the staging copy (internal disk). Width/height and the EXIF creation date, camera make and
model come from `sips -g`; GPS from `mdls` (best effort: Spotlight may not know a fresh file, then
it stays empty). HEIC/HEIF/TIFF and anything over MAX_SIDE pixels become `image.jpg` (sips
`-s format jpeg -Z MAX_SIDE`) so Claude gets a format it reads and a bounded size.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.files.lanes import tools

PROCESSOR = "sips"
VERSION = "1"
MAX_SIDE = 2048
# what Claude's Read tool shows as an image as is
DIRECT = ("image/jpeg", "image/png", "image/gif", "image/webp")


@dataclass
class ImageOut:
    input: Path | None  # what Claude reads (original or converted copy); None = nothing usable
    width: int | None = None
    height: int | None = None
    taken_at: str | None = None  # ISO 8601 (no zone: camera local time)
    gps_lat: float | None = None
    gps_lon: float | None = None
    camera: str | None = None
    params: dict = field(default_factory=dict)


def _prop(out: str, name: str) -> str | None:
    m = re.search(rf"^\s*{name}:\s*(.+?)\s*$", out, re.M)
    v = m.group(1) if m else None
    return None if v in (None, "", "<nil>", "(null)") else v


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _exif_date(v: str | None) -> str | None:
    m = re.match(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", v or "")
    return f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}:{m[6]}" if m else None


def _gps(out: str) -> tuple[float | None, float | None]:
    vals = [x.strip() for x in out.replace("\x00", "\n").splitlines() if x.strip()]
    try:
        lat, lon = float(vals[0]), float(vals[1])
    except (IndexError, ValueError):
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None
    return lat, lon


def run(src: Path, workdir: Path, mime: str | None, runner: tools.Runner = tools.run) -> ImageOut:
    r = runner(
        [
            tools.SIPS,
            "-g",
            "pixelWidth",
            "-g",
            "pixelHeight",
            "-g",
            "creation",
            "-g",
            "make",
            "-g",
            "model",
            str(src),
        ],
        30,
    )
    out = r.out if r.rc == 0 else ""
    w, h = _int(_prop(out, "pixelWidth")), _int(_prop(out, "pixelHeight"))
    camera = " ".join(x for x in (_prop(out, "make"), _prop(out, "model")) if x) or None
    res = ImageOut(input=None, width=w, height=h, taken_at=_exif_date(_prop(out, "creation")), camera=camera)
    g = runner([tools.MDLS, "-raw", "-name", "kMDItemLatitude", "-name", "kMDItemLongitude", str(src)], 15)
    if g.rc == 0:
        res.gps_lat, res.gps_lon = _gps(g.out)
    convert = (mime or "") not in DIRECT or (w or 0) > MAX_SIDE or (h or 0) > MAX_SIDE
    if convert:
        dest = workdir / "image.jpg"
        c = runner(
            [tools.SIPS, "-s", "format", "jpeg", "-Z", str(MAX_SIDE), str(src), "--out", str(dest)], 60
        )
        res.input = dest if c.rc == 0 and dest.is_file() else None
    else:
        res.input = src
    res.params = {"converted": convert, "max_side": MAX_SIDE, "sips_rc": r.rc}
    return res
