"""W19: spreadsheet, office and video lanes (files/lanes/more.py, sheet.py, office.py, video.py).

Offline: temp app home and temp 'HomeData' (tests/files_helpers.py). The real-type check uses the
system `file`; textutil, qlmanage and avconvert are a fake runner that records argv. The parsers
(CSV, XLSX, PPTX, DOCX fallback, MP4 boxes) run for real on files built here.
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import time
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from files_helpers import Env

from agent_harbor.config import AUTHORIZED_USER_ID, PINNED_CLAUDE_VERSION
from agent_harbor.files import callers, exit, spool
from agent_harbor.files.lanes import more, sheet, tools, video, zipxml
from agent_harbor.files.lanes.runner import enrich_root, request_name

OWNER = str(AUTHORIZED_USER_ID)
CT = (
    '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
    'content-types"><Default Extension="xml" ContentType="application/xml"/></Types>'
)
NS_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


# ---- fixtures built in memory -------------------------------------------------------------------


def _zip(parts: dict[str, str | bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def xlsx(sheet_xml: str | None = None, shared: list[str] = ("Fecha", "Concepto", "Monto", "Renta")) -> bytes:
    sst = "".join(f"<si><t>{s}</t></si>" for s in shared)
    rows = sheet_xml or (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
        '<c r="C1" t="s"><v>2</v></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>2026-10-01</t></is></c><c r="B2" t="s"><v>3</v></c>'
        '<c r="C2"><v>1500</v></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>2026-10-15</t></is></c><c r="B3" t="str"><v>Luz</v></c>'
        '<c r="C3"><v>320.5</v></c></row>'
    )
    return _zip(
        {
            "[Content_Types].xml": CT,
            "_rels/.rels": "<Relationships/>",
            "xl/workbook.xml": f'<workbook xmlns="{NS_S}" xmlns:r="{NS_R}"><sheets>'
            '<sheet name="Gastos" sheetId="1" r:id="rId7"/><sheet name="Vacia" sheetId="2" r:id="rId8"/>'
            "</sheets></workbook>",
            "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId7" Type="ws" Target="worksheets/data.xml"/>'
            '<Relationship Id="rId8" Type="ws" Target="/xl/worksheets/empty.xml"/></Relationships>',
            "xl/sharedStrings.xml": f'<sst xmlns="{NS_S}">{sst}</sst>',
            "xl/worksheets/data.xml": f'<worksheet xmlns="{NS_S}"><sheetData>{rows}</sheetData></worksheet>',
            "xl/worksheets/empty.xml": f'<worksheet xmlns="{NS_S}"><sheetData/></worksheet>',
        }
    )


def pptx(slides: list[str]) -> bytes:
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    parts: dict[str, str | bytes] = {
        "[Content_Types].xml": CT,
        "_rels/.rels": "<Relationships/>",
        "ppt/presentation.xml": '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
    }
    for i, t in enumerate(slides, 1):
        parts[f"ppt/slides/slide{i}.xml"] = (
            f'<p:sld xmlns:p="urn:p" xmlns:a="{a}"><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:sld>'
        )
    return _zip(parts)


def docx(text: str) -> bytes:
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>'
    return _zip({"[Content_Types].xml": CT, "_rels/.rels": "<Relationships/>", "word/document.xml": body})


def _box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _full(kind: bytes, payload: bytes) -> bytes:
    return _box(kind, b"\0\0\0\0" + payload)


def mp4(duration_s=12.5, w=1920, h=1080, audio=True, gps="+19.4326-099.1332/") -> bytes:
    """A structurally valid MP4 with moov AFTER mdat (the reader must seek past mdat)."""
    mvhd = _full(b"mvhd", struct.pack(">IIII", 3_900_000_000, 0, 1000, int(duration_s * 1000)) + b"\0" * 80)
    tkhd = _full(b"tkhd", b"\0" * 72 + struct.pack(">II", w << 16, h << 16))
    vtrak = _box(b"trak", tkhd + _box(b"mdia", _full(b"hdlr", b"\0\0\0\0vide" + b"\0" * 13)))
    atrak = _box(
        b"trak", _full(b"tkhd", b"\0" * 80) + _box(b"mdia", _full(b"hdlr", b"\0\0\0\0soun" + b"\0" * 13))
    )
    xyz = _box(b"\xa9xyz", struct.pack(">HH", len(gps), 0) + gps.encode())
    moov = _box(b"moov", mvhd + vtrak + (atrak if audio else b"") + _box(b"udta", xyz))
    return _box(b"ftyp", b"isom\0\0\x02\0isomiso2mp41") + _box(b"mdat", b"\0" * 4096) + moov


class FakeTools:
    """textutil / qlmanage / avconvert stand-ins. Records argv; writes the outputs they would."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.textutil_text = "Contrato de arrendamiento entre las partes, firmado en octubre de 2026.\n"
        self.ql_ok = True
        self.av_ok = True

    def names(self) -> list[str]:
        return [Path(c[0]).name for c in self.calls]

    def __call__(self, argv: list[str], timeout: float) -> tools.CmdResult:
        self.calls.append(list(argv))
        name = Path(argv[0]).name
        if name == "textutil":
            Path(argv[argv.index("-output") + 1]).write_text(self.textutil_text, encoding="utf-8")
            return tools.CmdResult(0, "")
        if name == "qlmanage":
            if not self.ql_ok:
                return tools.CmdResult(-1, "")
            outdir = Path(argv[argv.index("-o") + 1])
            (outdir / (Path(argv[-1]).name + ".png")).write_bytes(b"\x89PNG\r\n\x1a\n fake")
            return tools.CmdResult(0, "")
        if name == "avconvert":
            if not self.av_ok:
                return tools.CmdResult(1, "")
            Path(argv[argv.index("--output") + 1]).write_bytes(b"\0\0\0\x20ftypM4A fake audio")
            return tools.CmdResult(0, "")
        return tools.CmdResult(1, "")


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, lanes=True)
    e.fake = FakeTools()
    e.svc.lanes.runner = e.fake
    return e


def drop(env: Env, content: bytes, name: str, trusted=True, caption=None) -> Path:
    env.n += 1
    hid = f"h{env.n}"
    payload = env.cfg.tmp_dir / f"pilot-{hid}.bin"
    payload.write_bytes(content)
    src = {"original_name": name, "chat_id": "1", "message_id": str(env.n)}
    if trusted:
        src.update(channel="telegram", sender_id=OWNER)
    else:
        src.update(channel="mail", sender_id="someone@example.com")
    if caption:
        src["caption"] = caption
    return spool.write_handoff(
        env.cfg.spool_in, {"v": 1, "id": hid, "caller": "pilot", "file": str(payload), "source": src}
    )


def pending(env: Env) -> list[dict]:
    d = enrich_root(env.home) / "pending"
    return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))] if d.is_dir() else []


def requests(env: Env) -> list:
    return env.db.query("SELECT * FROM enrich_request ORDER BY request_id")


def frow(env: Env, fid: int = 1):
    return env.db.one(
        "SELECT f.*, c.path AS category FROM file f LEFT JOIN category c ON c.category_id = f.category_id"
        " WHERE f.file_id = ?",
        (fid,),
    )


def derived(env: Env, kind: str, fid: int = 1):
    return env.db.one(
        "SELECT * FROM derived WHERE file_id = ? AND kind = ? ORDER BY derived_id DESC LIMIT 1", (fid, kind)
    )


def answer(env: Env, req: dict, verdict: dict) -> None:
    name = request_name(req["request_id"], req["file_id"])
    (enrich_root(env.home) / "pending" / name).unlink(missing_ok=True)
    d = enrich_root(env.home) / "done"
    d.mkdir(parents=True, exist_ok=True)
    body = {
        "v": 1,
        "request_id": req["request_id"],
        "file_id": req["file_id"],
        "ok": True,
        "model": req["model"],
        "claude_version": PINNED_CLAUDE_VERSION,
        "verdict": verdict,
    }
    (d / name).write_text(json.dumps(body))


def verdict(**over) -> dict:
    v = {
        "kind": "document",
        "title": "Gastos de casa octubre 2026",
        "doc_date": "2026-10-01",
        "category": "home",
        "subfolder": "",
        "tags": ["budget"],
        "people": [],
        "orgs": [],
        "amounts": [],
        "dates": [],
        "summary": "Household expenses.",
        "text": "",
        "sensitive": False,
        "sensitive_reason": "",
        "confidence": 0.9,
        "reasons": ["headers"],
    }
    v.update(over)
    return v


# ---- the parsers --------------------------------------------------------------------------------


def test_csv_types_header_preview_and_schema_without_values(tmp_path):
    p = tmp_path / "x.csv"
    rows = ["Fecha;Concepto;Monto;Pagado"] + [
        f"2026-10-{d:02d};Café {d};{d * 10},50;si" for d in range(1, 31)
    ]
    p.write_bytes("\n".join(rows).encode("cp1252"))
    out = sheet.run(p, "csv", "gastos.csv")
    assert out.ok and out.params["delimiter"] == ";" and out.params["encoding"] == "cp1252"
    s = out.schema["sheets"][0]
    assert s["rows"] == 30 and s["header"] is True and not s["rows_truncated"]
    assert [(c["name"], c["type"]) for c in s["columns"]] == [
        ("Fecha", "date"),
        ("Concepto", "text"),
        ("Monto", "number"),
        ("Pagado", "bool"),
    ]
    assert "Café 1" in out.text and "Café 30" not in out.text  # preview is the first rows only
    assert "Café" not in json.dumps(out.schema)  # the schema carries no cell values


def test_xlsx_shared_inline_strings_rels_order(tmp_path):
    p = tmp_path / "x.xlsx"
    p.write_bytes(xlsx())
    out = sheet.run(p, "xlsx", "casa.xlsx")
    assert out.ok, out.error
    gastos, vacia = out.schema["sheets"]
    assert gastos["name"] == "Gastos" and gastos["rows"] == 2 and vacia["rows"] == 0
    assert [(c["name"], c["type"]) for c in gastos["columns"]] == [
        ("Fecha", "date"),
        ("Concepto", "text"),
        ("Monto", "number"),
    ]
    assert "Renta | 1500" in out.text and "Luz | 320.5" in out.text


def test_xml_with_doctype_is_refused_and_zip_bomb_rejected(tmp_path):
    p = tmp_path / "evil.xlsx"
    raw = _zip(
        {"xl/workbook.xml": '<!DOCTYPE w [<!ENTITY e SYSTEM "file:///etc/passwd">]><workbook>&e;</workbook>'}
    )
    p.write_bytes(raw)
    out = sheet.run(p, "xlsx", "evil.xlsx")
    assert not out.ok and "DTD" in out.error
    bomb = tmp_path / "bomb.zip"
    bomb.write_bytes(_zip({"xl/worksheets/sheet1.xml": " " * (8 * 1024 * 1024)}))
    with zipxml.open_zip(bomb) as zf, pytest.raises(zipxml.BadContainer, match="suspiciously"):
        zipxml.read(zf, "xl/worksheets/sheet1.xml", zipxml.MAX_PART_BYTES)


def test_mp4_reader_seeks_past_mdat_and_reads_gps(tmp_path):
    p = tmp_path / "v.mp4"
    p.write_bytes(mp4())
    m = video.read_meta(p)
    assert (m.duration_s, m.width, m.height, m.has_video, m.has_audio) == (12.5, 1920, 1080, True, True)
    assert (m.gps_lat, m.gps_lon) == (19.4326, -99.1332) and m.created_at.startswith("2027-")
    q = tmp_path / "not.mp4"
    q.write_bytes(b"\x1a\x45\xdf\xa3 matroska" + b"\0" * 100)
    assert video.read_meta(q) is None
    r = tmp_path / "trunc.mp4"
    r.write_bytes(mp4()[:-40])  # moov cut short: no crash
    assert video.read_meta(r) is None


def test_routing_sql_matches_lane_for():
    """CANDIDATE_SQL and lane_for must select exactly the same files (else a file loops or is lost)."""
    cases = [
        ("video", "video/mp4", "mp4"),
        ("video", "video/x-matroska", "mkv"),
        ("spreadsheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
        ("spreadsheet", "application/vnd.ms-excel", "xls"),
        ("office", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
        ("text", "text/rtf", "rtf"),
        ("text", "text/plain", "csv"),
        ("text", "text/plain", "txt"),
        ("text", "text/csv", "tsv"),
        ("archive", "application/zip", "pages"),
        ("archive", "application/zip", "numbers"),
        ("archive", "application/zip", "zip"),
        ("other", "application/msword", "doc"),
        ("other", "application/vnd.ms-powerpoint", "ppt"),
        ("other", "application/vnd.ms-excel.sheet.macroEnabled.12", "xlsm"),
        ("other", "application/vnd.oasis.opendocument.text", "odt"),
        ("other", "application/octet-stream", "bin"),
        ("audio", "audio/mpeg", "mp3"),
        ("pdf", "application/pdf", "pdf"),
    ]
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE file (id INTEGER, detected_type TEXT, mime TEXT, ext TEXT)")
    c.executemany("INSERT INTO file VALUES (?, ?, ?, ?)", [(i, *x) for i, x in enumerate(cases)])
    by_sql = {r[0] for r in c.execute("SELECT id FROM file f WHERE " + more.CANDIDATE_SQL)}
    by_py = {i for i, x in enumerate(cases) if more.lane_for(*x) is not None}
    assert by_sql == by_py
    assert (
        more.lane_for("text", "text/plain", "txt") is None
        and more.lane_for("audio", "audio/mpeg", "mp3") is None
    )


def test_format_comes_from_the_bytes_not_the_name(tmp_path):
    p = tmp_path / "original.docx"
    p.write_bytes(xlsx())  # a workbook renamed .docx
    assert more.sniff_format(p, "office", "application/zip", "docx") == "xlsx"
    p.write_bytes(b"{\\rtf1 hello}")
    assert more.sniff_format(p, "office", "text/rtf", "doc") == "rtf"
    p.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 100)
    assert more.sniff_format(p, "sheet", "application/vnd.ms-excel", "xls") == "preview"


def test_process_group_is_killed_on_timeout():
    """A hung helper that keeps the pipe open (qlmanage) must not block the lane past the timeout."""
    t0 = time.monotonic()
    r = tools.run(["/bin/sh", "-c", "sleep 30 & sleep 30"], 0.5)
    assert r.rc == -1 and time.monotonic() - t0 < 10


# ---- the lanes end to end -----------------------------------------------------------------------


def test_xlsx_lane_text_request_schema_and_sidecars(env):
    drop(env, xlsx(), "Gastos casa.xlsx")
    env.svc.tick()
    f = frow(env)
    assert f["detected_type"] == "spreadsheet" and f["status"] == "processing"
    (r,) = requests(env)
    # integration (wave B): files.sqlite 0004 lets enrich_request.lane hold the real lane
    assert (r["lane"], r["mode"], r["model"]) == ("sheet", "text", "sonnet")
    (req,) = pending(env)
    assert req["lane"] == "sheet" and req["input"] is None
    assert "Sheet 'Gastos'" in Path(req["text"]).read_text()
    assert env.fake.calls == []  # stdlib only: no external tool for xlsx
    schema = json.loads(derived(env, "schema")["inline"])
    assert schema["format"] == "xlsx" and schema["sheets"][0]["rows"] == 2
    meta = json.loads(derived(env, "meta")["inline"])
    assert meta["lane"] == "sheet" and meta["format"] == "xlsx" and meta["macros"] is False

    answer(env, req, verdict())
    env.svc.tick()
    assert frow(env)["category"] == "home"
    assert derived(env, "text")["processor"] == sheet.PROCESSOR
    exit.decide(env.p, callers.get(env.db, "pilot"), 1, "accept")
    env.svc.tick()
    assert frow(env)["status"] == "filed"
    files = env.mount_files()
    assert any(p.endswith(".schema.json") for p in files) and any(p.endswith(".txt") for p in files)


def test_csv_with_text_mime_routes_to_sheet(env):
    drop(env, b"name,amount\nRent,1500\nPower,320\n", "budget.csv")
    env.svc.tick()
    (req,) = pending(env)
    assert req["lane"] == "sheet" and "budget.csv" in Path(req["text"]).read_text()


def test_docx_via_textutil_forced_format_and_no_resources(env):
    drop(env, docx("Hola"), "contrato.docx")
    env.svc.tick()
    (argv,) = env.fake.calls
    assert Path(argv[0]).name == "textutil" and argv[argv.index("-format") + 1] == "docx"
    assert "-noload" in argv and "-nostore" in argv
    assert Path(argv[-1]).name == "original.docx" and "/staging/lanes/1/" in argv[-1]
    (req,) = pending(env)
    assert req["mode"] == "text" and "Contrato de arrendamiento" in Path(req["text"]).read_text()


def test_docx_falls_back_to_stdlib_when_textutil_gives_nothing(env):
    env.fake.textutil_text = ""
    drop(env, docx("Recibo de pago de colegiatura del mes de octubre"), "recibo.docx")
    env.svc.tick()
    (req,) = pending(env)
    assert "Recibo de pago de colegiatura" in Path(req["text"]).read_text()
    assert json.loads(derived(env, "meta")["inline"])["fallback"] == "stdlib-docx"


def test_pptx_slide_text_in_order(env):
    drop(env, pptx(["Plan de viaje Oaxaca", "Presupuesto y fechas"] * 6), "viaje.pptx")
    env.svc.tick()
    (req,) = pending(env)
    t = Path(req["text"]).read_text()
    assert t.index("slide 1") < t.index("slide 2") and "Presupuesto y fechas" in t
    assert env.fake.calls == []


def test_office_without_text_uses_quicklook_preview_or_catalogs_only(env):
    env.fake.textutil_text = ""
    drop(env, docx(""), "scan-only.docx")  # no text anywhere: a picture of page 1 instead
    env.svc.tick()
    assert env.fake.names() == ["textutil", "qlmanage"]
    (req,) = pending(env)
    assert req["mode"] == "image" and req["lane"] == "office" and Path(req["input"]).name == "preview.png"
    assert requests(env)[0]["lane"] == "office"
    env.fake.ql_ok = False  # qlmanage timed out / failed: catalog only
    drop(env, docx(" "), "empty.docx")
    env.svc.tick()
    r = requests(env)[1]
    assert r["status"] == "skipped" and "no readable text or image" in r["reason"]
    assert frow(env, 2)["status"] == "awaiting_confirm" and frow(env, 2)["category"] == "other"


def test_video_keyframe_metadata_and_no_audio_without_consumer(env):
    drop(env, mp4(), "IMG_0420.mp4")
    env.svc.tick()
    f = frow(env)
    assert (f["duration_s"], f["width"], f["height"]) == (12.5, 1920, 1080)
    assert (f["gps_lat"], f["gps_lon"]) == (19.4326, -99.1332)
    assert env.fake.names() == ["qlmanage"]  # no avconvert: nobody consumes the audio yet
    (req,) = pending(env)
    assert req["lane"] == "video" and req["mode"] == "image" and req["model"] == "sonnet"
    assert requests(env)[0]["lane"] == "video"
    assert json.loads(derived(env, "meta")["inline"])["audio"] == "no consumer"
    assert derived(env, "keyframe") is not None
    assert not more.audio_spool(env.home).exists()


def test_video_audio_track_handed_off_by_contract(env):
    root = more.audio_spool(env.home)
    root.mkdir(parents=True)  # the audio lane (consumer) exists
    drop(env, mp4(), "cumple.mp4", caption="privado")
    env.svc.tick()
    assert env.fake.names() == ["qlmanage", "avconvert"]
    av = env.fake.calls[1]
    assert (
        av[av.index("--preset") + 1] == "PresetAppleM4A"
        and "/staging/lanes/1/" in av[av.index("--source") + 1]
    )
    h = json.loads((root / "pending" / "v1.json").read_text())
    payload = Path(h["audio"])
    assert h["v"] == 1 and h["kind"] == "video-audio" and h["parent_file_id"] == 1
    assert payload == root / "payload" / "v1.m4a" and payload.is_file()
    assert h["audio_bytes"] == payload.stat().st_size and h["duration_s"] == 12.5
    assert not {"trusted", "private", "caption", "sender_id"} & set(h)  # consumer recomputes trust
    # the private caption still keeps the keyframe away from Claude
    assert pending(env) == [] and requests(env)[0]["status"] == "skipped"
    # unconsumed hand-offs are pruned after ORPHAN_DAYS
    old = time.time() - (more.ORPHAN_DAYS + 1) * 86400
    for p in (root / "pending" / "v1.json", payload):
        os.utime(p, (old, old))
    assert more.prune_audio_orphans(env.home) == 2 and not payload.exists()


def test_untrusted_sheet_cataloged_with_searchable_text(env):
    drop(env, xlsx(), "adjunto.xlsx", trusted=False)
    env.svc.tick()
    r = requests(env)[0]
    assert r["status"] == "skipped" and "Q11" in r["reason"] and pending(env) == []
    t = env.db.one("SELECT content FROM file_text WHERE file_id = 1")["content"]
    assert "Gastos" in t
    assert derived(env, "text")["processor"] == sheet.PROCESSOR


def test_zipxml_refuses_encrypted_and_missing_parts(tmp_path):
    p = tmp_path / "z.zip"
    p.write_bytes(_zip({"a.xml": "<a/>"}))
    with zipxml.open_zip(p) as zf, pytest.raises(zipxml.BadContainer):
        zipxml.read(zf, "../../etc/passwd", 100)


# ---- integration (wave B): files.sqlite 0004 and /reprocess of W19 lanes ------------------------


def test_migration_0004_rebuilds_enrich_request_keeping_rows_and_indexes(tmp_path, monkeypatch):
    from agent_harbor.files import store

    every = store.migration_files()
    monkeypatch.setattr(store, "migration_files", lambda: [m for m in every if m[0] <= 3])
    db = store.FilesDB(tmp_path / "files.sqlite")
    assert db.migrate() == [1, 2, 3]
    now = "2026-10-27T00:00:00.000000Z"
    with db.tx() as c:
        c.execute(
            "INSERT INTO file (scope, sha256, size, original_name, safe_name, status, received_at,"
            " updated_at) VALUES ('personal', ?, 1, 'a.pdf', 'a.pdf', 'landed', ?, ?)",
            ("a" * 64, now, now),
        )
        c.execute(
            "INSERT INTO enrich_request (file_id, lane, mode, model, trusted, status, reason, attempts,"
            " verdict, cost_usd, created_at, updated_at, purpose)"
            " VALUES (1, 'pdf', 'text', 'haiku', 1, 'done', NULL, 1, '{}', 0.02, ?, ?, 'refresh')",
            (now, now),
        )
        c.execute(
            "INSERT INTO enrich_request (file_id, lane, mode, status, created_at, updated_at)"
            " VALUES (1, 'image', 'none', 'skipped', ?, ?)",
            (now, now),
        )
        with pytest.raises(sqlite3.IntegrityError):  # the old CHECK
            c.execute(
                "INSERT INTO enrich_request (file_id, lane, mode, status, created_at, updated_at)"
                " VALUES (1, 'sheet', 'text', 'pending', ?, ?)",
                (now, now),
            )
    cols_before = [r[1] for r in db.query("PRAGMA table_info(enrich_request)")]
    rows_before = [tuple(r) for r in db.query("SELECT * FROM enrich_request ORDER BY request_id")]
    monkeypatch.setattr(store, "migration_files", lambda: [m for m in every if m[0] <= 4])
    assert db.migrate() == [4]
    assert [r[1] for r in db.query("PRAGMA table_info(enrich_request)")] == cols_before
    assert [tuple(r) for r in db.query("SELECT * FROM enrich_request ORDER BY request_id")] == rows_before
    idx = {
        r["name"]
        for r in db.query(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'enrich_request'"
        )
    }
    assert {"enrich_request_file", "enrich_request_status"} <= idx
    assert db.query("PRAGMA foreign_key_check") == [] and db.one("PRAGMA integrity_check")[0] == "ok"
    with db.tx() as c:
        for lane in ("sheet", "office", "video", "audio", "pdf", "image"):  # old values still valid
            c.execute(
                "INSERT INTO enrich_request (file_id, lane, mode, status, created_at, updated_at)"
                " VALUES (1, ?, 'text', 'pending', ?, ?)",
                (lane, now, now),
            )
        assert c.execute("SELECT purpose FROM enrich_request WHERE lane = 'sheet'").fetchone()[0] == "file"
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO enrich_request (file_id, lane, mode, status, created_at, updated_at)"
                " VALUES (1, 'bogus', 'text', 'pending', ?, ?)",
                (now, now),
            )
        with pytest.raises(sqlite3.IntegrityError):  # the foreign key to file still holds
            c.execute(
                "INSERT INTO enrich_request (file_id, lane, mode, status, created_at, updated_at)"
                " VALUES (99, 'pdf', 'text', 'pending', ?, ?)",
                (now, now),
            )
    db.close()


def test_reprocess_refresh_of_a_filed_spreadsheet_uses_its_lane(env):
    from agent_harbor.files import reprocess

    drop(env, xlsx(), "Gastos casa.xlsx")
    env.svc.tick()
    (req,) = pending(env)
    answer(env, req, verdict(confidence=0.5))
    env.svc.tick()
    exit.decide(env.p, callers.get(env.db, "pilot"), 1, "accept")
    env.svc.tick()
    assert frow(env)["status"] == "filed"
    q = reprocess.request(env.p, callers.get(env.db, "pilot"), 1)
    assert q["mode"] == "refresh"
    env.svc.tick()
    (req,) = pending(env)
    assert (
        req["lane"] == "sheet" and req["mode"] == "text" and "Sheet 'Gastos'" in Path(req["text"]).read_text()
    )
    r = requests(env)[-1]
    assert (r["lane"], r["purpose"], r["status"]) == ("sheet", "refresh", "pending")
    answer(env, req, verdict(title="Gastos de casa 2026 (revisado)"))
    env.svc.tick()
    f = frow(env)
    assert f["status"] == "filed" and f["title"].startswith("Gastos de casa 2026 (revisado)")
    assert requests(env)[-1]["status"] == "done"
