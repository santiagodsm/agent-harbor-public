"""W9: PDF and image lanes + the harbor-files side of file_enrich (files/lanes/).

Offline: temp app home and temp 'HomeData' mount (tests/files_helpers.py), the processors are a
fake runner that records every argv, the worker's verdict is written by the test. Never touches
/Volumes/HomeData, never runs Claude.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from files_helpers import Env

from agent_harbor.config import AUTHORIZED_USER_ID, PINNED_CLAUDE_VERSION
from agent_harbor.files import callers, exit, spool
from agent_harbor.files.lanes import policy, tools
from agent_harbor.files.lanes import verdict as fverdict
from agent_harbor.files.lanes.runner import DEADLINE_S, enrich_root, request_name, staging_root

PDF = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489") + b"\x00" * 64
OWNER = str(AUTHORIZED_USER_ID)
CATS = [
    "identity",
    "health",
    "finance",
    "home",
    "family",
    "work",
    "travel",
    "learning",
    "projects",
    "media",
    "notes",
    "other",
]


class FakeTools:
    """Stands in for pdftotext / sips / mdls. Records argv; writes pdftotext's output file."""

    def __init__(self, pdf_text: str = "", sips_out: str = "", gps: str = "(null)\n(null)"):
        self.calls: list[list[str]] = []
        self.pdf_text = pdf_text
        self.sips_out = sips_out
        self.gps = gps

    def __call__(self, argv: list[str], timeout: float) -> tools.CmdResult:
        self.calls.append(list(argv))
        name = Path(argv[0]).name
        if name == "pdftotext":
            Path(argv[-1]).write_text(self.pdf_text, encoding="utf-8")
            return tools.CmdResult(0, "")
        if name == "sips" and "--out" in argv:
            Path(argv[argv.index("--out") + 1]).write_bytes(b"\xff\xd8\xff jpeg")
            return tools.CmdResult(0, "")
        if name == "sips":
            return tools.CmdResult(0, self.sips_out)
        if name == "mdls":
            return tools.CmdResult(0, self.gps)
        return tools.CmdResult(1, "")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "pdftotext_bin", lambda: "/opt/homebrew/bin/pdftotext")
    e = Env(tmp_path, lanes=True)
    e.fake = FakeTools(pdf_text=("Chase Bank statement October 2026 " * 20 + "\f") * 2)
    e.svc.lanes.runner = e.fake
    return e


def drop(env: Env, content: bytes, name="statement.pdf", trusted=True, caption=None) -> Path:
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


def requests(env: Env) -> list:
    return env.db.query("SELECT * FROM enrich_request ORDER BY request_id")


def file_row(env: Env, fid: int = 1):
    return env.db.one(
        "SELECT f.*, c.path AS category FROM file f LEFT JOIN category c ON c.category_id = f.category_id"
        " WHERE f.file_id = ?",
        (fid,),
    )


def pending_files(env: Env) -> list[Path]:
    d = enrich_root(env.home) / "pending"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def answer(env: Env, req: dict | None = None, ok=True, verdict: dict | None = None, **extra) -> None:
    """What the worker writes into done/ (the worker side is tested in test_file_enrich_worker)."""
    if req is None:
        req = json.loads(pending_files(env)[0].read_text())
    name = request_name(req["request_id"], req["file_id"])
    (enrich_root(env.home) / "pending" / name).unlink(missing_ok=True)
    body = {
        "v": 1,
        "request_id": req["request_id"],
        "file_id": req["file_id"],
        "ok": ok,
        "model": req["model"],
        "cost_usd": 0.01,
        "num_turns": 2,
        "duration_ms": 1234,
        "claude_version": PINNED_CLAUDE_VERSION,
        **extra,
    }
    if verdict is not None:
        body["verdict"] = verdict
    d = enrich_root(env.home) / "done"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(body))


def good_verdict(**over) -> dict:
    v = {
        "kind": "document",
        "title": "Chase statement October 2026 card 4111 1111 1111 1111",
        "doc_date": "2026-10-01",
        "category": "finance",
        "subfolder": "chase-bank",
        "tags": ["statement", "bank"],
        "people": ["Sam Rivera"],
        "orgs": ["Chase"],
        "amounts": [{"value": 1234.5, "currency": "USD"}],
        "dates": [{"date": "2026-11-15", "what": "payment due"}],
        "summary": "Monthly statement for account 123456789012.",
        "text": "",
        "sensitive": False,
        "sensitive_reason": "",
        "confidence": 0.9,
        "reasons": ["bank letterhead"],
    }
    v.update(over)
    return v


# ---- the lanes ----------------------------------------------------------------------------------


def test_text_pdf_enriched_verdict_becomes_masked_proposal_and_sidecar(env):
    drop(env, PDF)
    env.svc.tick()
    f = file_row(env)
    assert f["status"] == "processing" and f["pages"] == 2
    (r,) = requests(env)
    assert (r["lane"], r["mode"], r["model"], r["status"], r["trusted"]) == (
        "pdf",
        "text",
        "sonnet",
        "pending",
        1,
    )
    req = json.loads(pending_files(env)[0].read_text())
    assert req["input"] is None and Path(req["text"]).is_relative_to(staging_root(env.home))
    assert "Chase Bank" in Path(req["text"]).read_text()
    assert set(req["categories"]) == set(CATS)

    answer(env, req, verdict=good_verdict())
    env.svc.tick()
    f = file_row(env)
    assert f["status"] == "awaiting_confirm" and f["category"] == "finance" and f["subfolder"] == "chase-bank"
    assert "4111" not in f["title"].replace("***1111", "") and "***1111" in f["title"]
    assert "***9012" in f["summary"] and "123456789012" not in f["summary"]
    assert f["classified_by"] == "model:sonnet"
    r = requests(env)[0]
    assert r["status"] == "done" and r["cost_usd"] == 0.01 and r["claude_version"] == PINNED_CLAUDE_VERSION
    ents = {(e["kind"], e["value"]) for e in env.db.query("SELECT * FROM entity WHERE file_id = 1")}
    assert ("org", "Chase") in ents and ("amount", "1234.5 USD") in ents and ("date", "payment due") in ents
    assert env.db.one("SELECT content FROM file_text WHERE file_id = 1")["content"].startswith("Chase Bank")
    assert "proposal" in env.kinds()
    assert not (staging_root(env.home) / "1").exists()  # staging copy removed once done

    exit.decide(env.p, callers.get(env.db, "pilot"), 1, "accept")
    env.svc.tick()
    assert file_row(env)["status"] == "filed"
    sidecars = [p for p in env.mount_files() if p.endswith(".txt")]
    assert len(sidecars) == 1 and "/finance/chase-bank/2026/" in sidecars[0]


def test_scanned_pdf_goes_to_claude_as_the_staged_pdf(env):
    env.fake.pdf_text = "\f\f\f"  # three pages, no text layer
    drop(env, PDF, name="scan.pdf")
    env.svc.tick()
    (r,) = requests(env)
    assert (r["mode"], r["model"]) == ("pdf", "sonnet")
    req = json.loads(pending_files(env)[0].read_text())
    assert req["text"] is None and Path(req["input"]).name == "original.pdf"
    assert (
        Path(req["input"]).is_relative_to(staging_root(env.home)) and Path(req["input"]).read_bytes() == PDF
    )
    answer(env, req, verdict=good_verdict(text="Transcribed page. CURP GODE561231HDFRRN09"))
    env.svc.tick()
    t = env.db.one("SELECT content FROM file_text WHERE file_id = 1")["content"]
    assert t.startswith("Transcribed page.") and "GODE561231" not in t and "***RN09" in t
    d = env.db.one(
        "SELECT processor FROM derived WHERE file_id = 1 AND kind = 'text' AND superseded_by IS NULL"
    )
    assert d["processor"] == "claude-file-enrich"


def test_image_lane_metadata_and_caption(env):
    env.fake.sips_out = (
        "/x/original.png\n  pixelWidth: 4032\n  pixelHeight: 3024\n  creation: 2026:10:20 18:30:05\n"
        "  make: Apple\n  model: iPhone 15\n"
    )
    env.fake.gps = "19.4326\n-99.1332\n"
    drop(env, PNG, name="IMG_0001.png")
    env.svc.tick()
    f = file_row(env)
    assert (f["width"], f["height"], f["exif_taken_at"]) == (4032, 3024, "2026-10-20T18:30:05")
    assert (f["gps_lat"], f["gps_lon"]) == (19.4326, -99.1332)
    req = json.loads(pending_files(env)[0].read_text())
    assert req["mode"] == "image" and Path(req["input"]).name == "image.jpg"  # > 2048 px: resized copy
    answer(
        env,
        req,
        verdict=good_verdict(
            kind="photo", category="media", subfolder="", text="", summary="Sunset over a lake."
        ),
    )
    env.svc.tick()
    assert file_row(env)["category"] == "media"
    assert env.db.one("SELECT inline FROM derived WHERE file_id = 1 AND kind = 'caption'")["inline"] == (
        "Sunset over a lake."
    )


def test_private_caption_never_reaches_claude(env):
    drop(env, PDF, caption="Pasaporte, privado")
    env.svc.tick()
    assert pending_files(env) == []
    (r,) = requests(env)
    assert r["status"] == "skipped" and "private" in r["reason"]
    f = file_row(env)
    assert f["status"] == "awaiting_confirm" and f["category"] == "other" and f["sensitivity"] == "sensitive"
    assert f["confidence"] == 0.0
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = 1") is None
    assert (
        env.db.one("SELECT 1 FROM derived WHERE file_id = 1 AND inline IS NOT NULL AND kind = 'text'") is None
    )


def test_untrusted_source_cataloged_without_enrichment_until_switch(env):
    drop(env, PDF, trusted=False)
    env.svc.tick()
    assert pending_files(env) == []
    r = requests(env)[0]
    assert r["status"] == "skipped" and "Q11" in r["reason"] and r["trusted"] == 0
    f = file_row(env)
    assert (
        f["status"] == "awaiting_confirm" and f["category"] == "other" and f["classified_by"] == "lane:local"
    )
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = 1") is not None  # local text still searchable

    marker = policy.switch_path(env.home)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("9.9.9\n")  # verified on another version: still closed
    drop(env, PDF + b"2", trusted=False)
    env.svc.tick()
    assert requests(env)[1]["status"] == "skipped"

    marker.write_text(PINNED_CLAUDE_VERSION + "\n")
    drop(env, PDF + b"3", trusted=False)
    env.svc.tick()
    r3 = requests(env)[2]
    assert r3["status"] == "pending" and r3["trusted"] == 0
    assert json.loads(pending_files(env)[0].read_text())["caption"] is None


def test_real_type_mismatch_recorded_and_routed_by_content(env):
    drop(env, PNG, name="invoice.pdf")
    env.svc.tick()
    f = file_row(env)
    assert f["detected_type"] == "image" and f["type_mismatch"] == 1
    (r,) = requests(env)
    assert r["lane"] == "image"
    meta = json.loads(env.db.one("SELECT inline FROM derived WHERE file_id = 1 AND kind = 'meta'")["inline"])
    assert meta["type_mismatch"] is True and meta["ext"] == "pdf" and meta["detected_mime"] == "image/png"
    assert json.loads(pending_files(env)[0].read_text())["type_mismatch"] is True


def test_processors_work_only_on_the_staging_copy(env):
    env.fake.sips_out = "  pixelWidth: 100\n  pixelHeight: 100\n"
    drop(env, PDF)
    drop(env, PNG, name="a.png")
    env.svc.tick()
    assert len(env.fake.calls) >= 3
    stage = staging_root(env.home).resolve()
    for argv in env.fake.calls:
        for a in argv[1:]:
            if a.startswith("/"):
                assert Path(a).resolve().is_relative_to(stage), argv
                assert not Path(a).resolve().is_relative_to(env.mount.resolve()), argv


def test_invalid_verdict_retried_once_then_catalog_only(env):
    drop(env, PDF)
    env.svc.tick()
    answer(env, verdict={"category": "Not A Category", "confidence": 0.9, "sensitive": False})
    env.svc.tick()
    r = requests(env)[0]
    assert r["status"] == "pending" and r["attempts"] == 1 and len(pending_files(env)) == 1
    answer(env, ok=False, error="claude run failed: timeout")
    env.svc.tick()
    r = requests(env)[0]
    assert r["status"] == "failed" and pending_files(env) == []
    f = file_row(env)
    assert (
        f["status"] == "awaiting_confirm" and f["category"] == "other" and f["classified_by"] == "lane:local"
    )


def test_worker_refusal_without_retry_falls_back_at_once(env):
    drop(env, PDF)
    env.svc.tick()
    answer(env, ok=False, retry=False, error="untrusted enrichment is off (Q11 switch)")
    env.svc.tick()
    assert requests(env)[0]["status"] == "failed" and file_row(env)["category"] == "other"


def test_human_decision_before_the_verdict_wins(env):
    drop(env, PDF)
    env.svc.tick()
    req = json.loads(pending_files(env)[0].read_text())
    exit.decide(env.p, callers.get(env.db, "pilot"), 1, "change", {"category": "travel"})
    assert file_row(env)["status"] == "filed"
    answer(env, req, verdict=good_verdict())
    env.svc.tick()
    assert requests(env)[0]["status"] == "skipped"
    assert file_row(env)["category"] == "travel"


def test_sensitive_verdict_keeps_no_text(env):
    env.fake.pdf_text = "\f"
    drop(env, PDF)
    env.svc.tick()
    answer(
        env,
        verdict=good_verdict(
            category="identity",
            subfolder="passport",
            sensitive=True,
            sensitive_reason="passport",
            text="P<UTO RIVERA A12345678",
        ),
    )
    env.svc.tick()
    f = file_row(env)
    assert f["sensitivity"] == "sensitive" and f["category"] == "identity"
    assert env.db.one("SELECT 1 FROM file_text WHERE file_id = 1") is None
    assert env.db.one("SELECT inline FROM derived WHERE file_id = 1 AND kind = 'text'")["inline"] is None
    assert env.db.one("SELECT 1 FROM derived WHERE file_id = 1 AND kind = 'summary'") is not None


def test_no_verdict_in_time_gives_catalog_only_proposal(env):
    drop(env, PDF)
    env.svc.tick()
    with env.db.tx() as c:
        c.execute("UPDATE enrich_request SET created_at = '2000-01-01T00:00:00.000000Z'")
    assert DEADLINE_S < 10**9
    env.svc.tick()
    assert requests(env)[0]["status"] == "failed" and pending_files(env) == []
    assert file_row(env)["status"] == "awaiting_confirm"


def test_stuck_claim_is_requeued(env):
    drop(env, PDF)
    env.svc.tick()
    p = pending_files(env)[0]
    claimed = enrich_root(env.home) / "claimed" / p.name
    claimed.parent.mkdir(parents=True, exist_ok=True)
    p.rename(claimed)
    env.svc.tick()
    assert requests(env)[0]["status"] == "claimed"
    with env.db.tx() as c:
        c.execute("UPDATE enrich_request SET updated_at = '2000-01-01T00:00:00.000000Z'")
    # keep it inside the overall deadline
    with env.db.tx() as c:
        c.execute("UPDATE enrich_request SET created_at = ?", (env.db.now(),))
    env.svc.tick()
    r = requests(env)[0]
    assert r["status"] == "pending" and r["attempts"] == 1 and not claimed.exists() and pending_files(env)


def test_forged_verdict_for_unknown_request_is_refused(env):
    drop(env, PDF)
    env.svc.tick()
    d = enrich_root(env.home) / "done"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r99-f1.json").write_text(
        json.dumps({"request_id": 99, "file_id": 1, "ok": True, "verdict": good_verdict()})
    )
    env.svc.tick()
    assert file_row(env)["status"] == "processing"
    assert (enrich_root(env.home) / "bad" / "r99-f1.json").exists()


def test_drive_down_keeps_the_file_landed(env):
    drop(env, PDF)
    env.svc.tick()  # lands and requests; now a second file with the drive gone during staging
    from agent_harbor.volume_guard import VolumeUnavailable

    drop(env, PDF + b"x")
    orig = env.p.homedata.copy_out

    def down(*a, **k):
        env.guard.fail = VolumeUnavailable("gone")
        return orig(*a, **k)

    env.p.homedata.copy_out = down
    env.svc.tick()
    assert file_row(env, 2)["status"] == "landed" and len(requests(env)) == 1


# ---- policy and verdict units -------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expect",
    [
        ("card 4111 1111 1111 1111 ok", "card ***1111 ok"),
        ("SSN 123-45-6789", "SSN ***6789"),
        ("acct 123456789012", "acct ***9012"),
        ("passport A12345678", "passport ***5678"),
        ("on 2026-10-27 12:30 total 1,234.50", "on 2026-10-27 12:30 total 1,234.50"),
        ("claim 4471 invoice 20261027", "claim 4471 invoice 20261027"),
        ("CLABE 002180700123456789", "CLABE ***6789"),
    ],
)
def test_mask_ids(text, expect):
    assert policy.mask_ids(text) == expect


def test_trust_and_private():
    assert policy.is_trusted("telegram", OWNER)
    assert not policy.is_trusted("telegram", "12345")
    assert not policy.is_trusted("mail", OWNER)
    assert not policy.is_trusted(None, None)
    assert policy.is_private(["foo", "PRIVATE scan"]) and policy.is_private(["es privado"])
    assert not policy.is_private(["privately held", None, ""])


def test_verdict_validation():
    v = fverdict.validate(good_verdict(subfolder="Chase Bank!", confidence=1.7), CATS)
    assert v["subfolder"] == "chase-bank" and v["confidence"] == 1.0
    assert fverdict.validate(good_verdict(category="pets"), CATS)["confidence"] <= 0.5
    for bad in ({"category": "../x"}, {"confidence": "high"}, {"sensitive": "no"}, {"confidence": True}):
        with pytest.raises(fverdict.VerdictError):
            fverdict.validate(good_verdict(**bad), CATS)
    with pytest.raises(fverdict.VerdictError):
        fverdict.validate("not json", CATS)


def test_skill_schema_file_matches_code():
    root = Path(__file__).resolve().parents[1] / "skills" / "file-enrich"
    assert json.loads((root / "schema.json").read_text()) == fverdict.schema(CATS)
    assert (root / "SKILL.md").read_text().startswith("---\nname: file-enrich")
