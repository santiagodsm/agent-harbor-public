"""W5 harbor-files core: spool, front, exit, scopes, HomeData guard, catalog, index files, gates.

Temp dirs only; /Volumes/HomeData is never touched (files_helpers.Env)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path, PurePosixPath

import pytest
from files_helpers import Env

from agent_harbor.files import callers, catalog, exit, front, index_files, paths, spool
from agent_harbor.files.homedata import DriveUnavailable, HomeData
from agent_harbor.files.resources import Reading, ResourceBusy, ResourceGate
from agent_harbor.files.rules import FileFacts, RuleMatch
from agent_harbor.files.store import migration_files
from agent_harbor.volume_guard import VolumeUnavailable

PDF = b"%PDF-1.4\n" + b"factura de prueba\n" * 50


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def tick(env: Env) -> dict:
    return env.svc.tick(now=0.0)  # now=0: the index rebuild waits for its interval


def only_file(env: Env):
    rows = env.db.query("SELECT * FROM file")
    assert len(rows) == 1
    return rows[0]


def file_it(env: Env, file_id: int, **fields):
    pilot = callers.get(env.db, "pilot")
    fields.setdefault("category", "finance")
    return exit.decide(env.p, pilot, file_id, "change", fields)


# ---- migration -------------------------------------------------------------------------------


def test_migration_creates_catalog_without_rule_table(env):
    assert env.db.schema_version() == len(migration_files())  # W9 added 0002
    assert env.db.migrate() == []  # idempotent
    tables = {r[0] for r in env.db.query("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
    for t in (
        "caller",
        "category",
        "file",
        "file_source",
        "derived",
        "file_text",
        "file_fts",
        "entity",
        "tag",
        "file_tag",
        "decision",
        "job",
    ):
        assert t in tables
    assert "rule" not in tables  # Q5: rules live in agent.sqlite (W22)
    assert env.db.one("SELECT COUNT(*) AS n FROM category WHERE level = 1")["n"] == 12


# ---- spool / front ---------------------------------------------------------------------------


def test_spool_ingest_lands_and_is_idempotent_across_a_restart(env, monkeypatch):
    j = env.drop(PDF)
    # crash right after landing, before the hand-off leaves the spool
    real_finish = spool.finish
    monkeypatch.setattr(spool, "finish", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        front.process_handoff(env.p, j, "pilot")
    f = only_file(env)
    assert f["status"] == "landed" and j.exists()
    monkeypatch.setattr(spool, "finish", real_finish)

    env.restart()
    assert tick(env)["processed"] == 1
    f = only_file(env)
    assert f["status"] == "landed" and f["sha256"] == sha(PDF)
    assert env.db.one("SELECT COUNT(*) AS n FROM file_source")["n"] == 1  # one arrival, not two
    assert not j.exists() and (j.parent / "done" / j.name).exists()
    inbox = env.mount / f["inbox_path"]
    assert inbox.read_bytes() == PDF
    assert f["inbox_path"].startswith(f"agent-harbor/inbox/personal/{f['received_at'][:10]}/{f['file_id']}-")
    assert not list(env.cfg.tmp_dir.iterdir())  # caller payload removed once landed
    assert "landed" in env.kinds()

    # the same hand-off dropped again (caller retry) is still one arrival
    payload = env.cfg.tmp_dir / "again.bin"
    payload.write_bytes(PDF)
    spool.write_handoff(env.cfg.spool_in, {"v": 1, "id": "h1", "caller": "pilot", "file": str(payload)})
    tick(env)
    assert env.db.one("SELECT COUNT(*) AS n FROM file_source")["n"] == 1
    assert env.db.one("SELECT COUNT(*) AS n FROM file")["n"] == 1


def test_crash_before_landing_resumes_from_the_spool(env, monkeypatch):
    j = env.drop(PDF)
    monkeypatch.setattr(front, "land", lambda p, fid: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        front.process_handoff(env.p, j, "pilot")
    assert only_file(env)["status"] == "received"
    monkeypatch.undo()
    env.restart()
    tick(env)
    assert only_file(env)["status"] == "landed" and not j.exists()


def test_dedupe_per_scope_adds_a_source_row(env):
    env.drop(PDF, name="a.pdf")
    tick(env)
    fid = only_file(env)["file_id"]
    env.drop(PDF, name="b.pdf")
    tick(env)
    assert env.db.one("SELECT COUNT(*) AS n FROM file")["n"] == 1
    srcs = env.db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (fid,))
    assert [s["is_duplicate"] for s in srcs] == [0, 1] and srcs[1]["original_name"] == "b.pdf"
    dup = [e for e in env.events() if e["kind"] == "duplicate"]
    assert len(dup) == 1 and dup[0]["file_id"] == fid
    # same bytes in another scope is a different file
    env.drop(PDF, scope="project:harbor")
    tick(env)
    assert env.db.one("SELECT COUNT(*) AS n FROM file")["n"] == 2
    assert len([p for p in env.mount_files() if "/inbox/" in "/" + p]) == 2


def test_type_mismatch_is_recorded(env):
    env.drop(b"PK\x03\x04" + b"\x00" * 100, name="not-really.pdf")
    tick(env)
    f = only_file(env)
    assert f["ext"] == "pdf" and f["type_mismatch"] == 1 and f["mime"] != "application/pdf"


def test_bad_handoffs_go_to_bad(env, tmp_path):
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x")
    j1 = spool.write_handoff(env.cfg.spool_in, {"v": 1, "id": "o1", "caller": "pilot", "file": str(outside)})
    link = env.cfg.tmp_dir / "link.bin"
    link.symlink_to(outside)
    j2 = spool.write_handoff(env.cfg.spool_in, {"v": 1, "id": "o2", "caller": "pilot", "file": str(link)})
    j3 = env.cfg.spool_in / "pilot" / "x.json"
    j3.write_text("{not json")
    assert tick(env)["bad"] == 3
    for j in (j1, j2, j3):
        assert (j.parent / "bad" / j.name).exists()
    assert env.db.one("SELECT COUNT(*) AS n FROM file")["n"] == 0


# ---- scopes ----------------------------------------------------------------------------------


def test_a_caller_cannot_touch_another_scope(env):
    # pilot may not ingest into family/shared
    j = env.drop(PDF, scope="family/shared")
    tick(env)
    assert (j.parent / "bad" / j.name).exists() and env.db.one("SELECT COUNT(*) AS n FROM file")["n"] == 0
    assert any(e["kind"] == "failed" for e in env.events())
    # a family file is invisible to pilot: get, find, decide all look like "not found"
    env.drop(PDF, caller="family", name="Facturación.pdf")
    tick(env)
    f = only_file(env)
    assert f["scope"] == "family/shared"
    family, pilot = callers.get(env.db, "family"), callers.get(env.db, "pilot")
    assert catalog.get(env.db, f["file_id"], pilot.allowed_scopes) is None
    with pytest.raises(exit.NotFound):
        exit.decide(env.p, pilot, f["file_id"], "change", {"category": "finance"})
    exit.decide(env.p, family, f["file_id"], "change", {"category": "finance", "title": "Facturación"})
    assert catalog.find(env.db, "facturacion", pilot.allowed_scopes) == []
    assert len(catalog.find(env.db, "facturacion", family.allowed_scopes)) == 1
    assert env.mount_files()[0].startswith("agent-harbor/family/shared/library/finance/")


def test_scope_patterns_and_registration():
    assert paths.scope_matches("project:harbor", "project:*")
    assert not paths.scope_matches("project:", "project:*")
    assert not paths.scope_matches("personal", "project:*")
    assert paths.scope_matches("family/private/andy", "family/*")
    assert not paths.scope_allowed("family/private/andy", ["family/shared"])
    for bad in ("../x", "personal/..", "project:../x", "family/private/", "Personal", "project:A"):
        with pytest.raises(paths.BadPath):
            paths.validate_scope(bad)


def test_register_caller_validates(env):
    with pytest.raises(callers.CallerError):
        callers.register(env.db, "x", "tok-x", ["personal"], "personal")  # name too short
    with pytest.raises(callers.CallerError):
        callers.register(env.db, "other", "tok-other", ["personal"], "family/shared")
    callers.register(env.db, "pilot", "tok-pilot", ["personal"], "personal", enabled=False)
    with pytest.raises(callers.CallerError):
        callers.get(env.db, "pilot")


# ---- HomeData guard and timeouts -------------------------------------------------------------


def test_uuid_guard_failure_fails_closed_and_retries(env):
    env.guard.fail = VolumeUnavailable("volume at /x has UUID OTHER")
    j = env.drop(PDF)
    stats = tick(env)
    assert stats["retry"] == 1
    f = only_file(env)
    assert f["status"] == "received" and "drive not responding" in f["last_error"]
    assert j.exists() and env.mount_files() == []  # nothing written anywhere
    assert env.kinds() == ["drive_not_responding"]  # no receipt
    assert not (env.home / "agent-harbor").exists()  # never falls back to the internal disk
    env.guard.fail = None
    tick(env)
    assert only_file(env)["status"] == "landed" and not j.exists()


def test_real_guard_refuses_a_plain_directory(tmp_path):
    hd = HomeData(tmp_path, "00000000-1111-4222-8333-444444444444", timeout_s=2)
    with pytest.raises(DriveUnavailable, match="drive not responding"):
        hd.check()
    assert hd.last_status == "not responding"


def test_hung_drive_times_out(tmp_path):
    gate = threading.Event()
    hd = HomeData(tmp_path, "U", guard=gate.wait, guard_timeout_s=0.3)
    t = time.monotonic()
    with pytest.raises(DriveUnavailable):
        hd.check()
    assert time.monotonic() - t < 2
    gate.set()
    # a hung copy is bounded too
    gate2 = threading.Event()
    hd2 = HomeData(tmp_path, "U", guard=lambda: None, copy_base_s=0.3)
    hd2._copy_file = lambda src, partial: gate2.wait()
    src = tmp_path / "s.bin"
    src.write_bytes(b"abc")
    t = time.monotonic()
    with pytest.raises(DriveUnavailable):
        hd2.copy_in(src, PurePosixPath("agent-harbor/inbox/x"), sha(b"abc"), 3, tag="1")
    assert time.monotonic() - t < 2
    gate2.set()


def test_homedata_refuses_paths_outside_the_root(tmp_path):
    hd = HomeData(tmp_path, "U", guard=lambda: None)
    for bad in ("/etc/passwd", "agent-harbor/../x", "other/x", ""):
        with pytest.raises(ValueError):
            hd.path(bad)


# ---- exit ------------------------------------------------------------------------------------


def test_inbox_copy_deleted_only_after_the_filed_hash_verifies(env, monkeypatch):
    env.drop(PDF, name="Estado de cuenta.pdf")
    tick(env)
    f = only_file(env)
    inbox = env.mount / f["inbox_path"]

    # 1. the copy is corrupted on the way: partial removed, nothing filed, inbox kept
    def corrupt(src, partial):
        Path(partial).write_bytes(b"garbage")

    monkeypatch.setattr(env.hd, "_copy_file", corrupt)
    assert (
        file_it(env, f["file_id"], subject="chase-bank", title="Estado de cuenta octubre")["status"]
        == "filing"
    )
    assert inbox.exists()
    assert not [p for p in env.mount_files() if "/library/" in p]

    # 2. the copy lands but the read-back of the filed file disagrees: inbox still kept
    monkeypatch.undo()
    real_sha = env.hd.sha256
    monkeypatch.setattr(
        env.hd, "sha256", lambda rel, size=0: "0" * 64 if "/library/" in str(rel) else real_sha(rel)
    )
    assert exit.file_now(env.p, f["file_id"]) == "filing"
    assert inbox.exists()

    # 3. healthy drive: the service resumes, verifies, writes .meta.json, then removes the inbox copy
    monkeypatch.undo()
    assert tick(env)["filed"] == 1
    f = only_file(env)
    assert f["status"] == "filed" and f["inbox_path"] is None and not inbox.exists()
    final = env.mount / f["final_path"]
    assert final.read_bytes() == PDF
    assert f["final_path"] == (
        f"agent-harbor/personal/library/finance/chase-bank/{f['received_at'][:4]}/"
        f"{f['received_at'][:10]}_estado-de-cuenta-octubre_{sha(PDF)[:8]}.pdf"
    )
    meta = json.loads(final.with_name(final.stem + ".meta.json").read_text())
    assert meta["file"]["sha256"] == sha(PDF) and meta["file"]["category"] == "finance"
    assert meta["file"]["sources"][0]["original_name"] == "Estado de cuenta.pdf"
    assert "staging_path" not in meta["file"] and "inbox_path" not in meta["file"]
    assert not [p for p in env.mount_files() if ".partial-" in p]
    assert "filed" in env.kinds()


def test_destination_is_built_by_code_only(env):
    env.drop(PDF)
    tick(env)
    fid = only_file(env)["file_id"]
    pilot = callers.get(env.db, "pilot")
    for bad in (
        {"category": "../etc"},
        {"category": "finance", "subject": "a/b"},
        {"category": "finance", "subject": "../../x"},
        {"category": "finance", "doc_date": "2026-13-01"},
        {"category": "Finance"},
    ):
        with pytest.raises(exit.DecisionError):
            exit.decide(env.p, pilot, fid, "change", bad)
    # an unknown top-level category is never created
    with pytest.raises(exit.DecisionError, match="approval"):
        exit.decide(env.p, pilot, fid, "change", {"category": "pets"})
    assert env.db.one("SELECT COUNT(*) AS n FROM category")["n"] == 12
    # a hostile title is slugged; the path stays under the library
    exit.decide(
        env.p,
        pilot,
        fid,
        "change",
        {"category": "finance", "title": "../../../etc/passwd", "doc_date": "2025-02-03"},
    )
    fp = only_file(env)["final_path"]
    assert fp == f"agent-harbor/personal/library/finance/2025/2025-02-03_etc-passwd_{sha(PDF)[:8]}.pdf"


def test_lane_verdict_proposal_unknown_category_and_accept(env):
    env.drop(PDF)
    tick(env)
    fid = only_file(env)["file_id"]
    exit.propose(env.p, fid, {"category": "pets", "title": "Vacunas"}, by="model")
    assert "needs_category_approval" in env.kinds()
    assert env.db.one("SELECT COUNT(*) AS n FROM category")["n"] == 12
    pilot = callers.get(env.db, "pilot")
    with pytest.raises(exit.DecisionError):
        exit.decide(env.p, pilot, fid, "accept")
    exit.propose(
        env.p,
        fid,
        {"category": "health", "title": "Vacunas", "tags": ["Vacunas", "Perro"], "confidence": 0.9},
        by="model",
    )
    assert only_file(env)["sensitivity"] == "sensitive"  # health is sensitive by default
    assert exit.decide(env.p, pilot, fid, "accept")["status"] == "filed"
    assert catalog.get(env.db, fid, pilot.allowed_scopes)["tags"] == ["perro", "vacunas"]


def test_reject_moves_to_trash(env):
    env.drop(PDF)
    tick(env)
    f = only_file(env)
    pilot = callers.get(env.db, "pilot")
    assert exit.decide(env.p, pilot, f["file_id"], "reject")["status"] == "rejected"
    assert [p for p in env.mount_files() if "/inbox/_trash/personal/" in "/" + p]
    assert not (env.mount / f["inbox_path"]).exists()


def test_rules_seam_is_called_with_domain_files(tmp_path):
    seen: list[tuple[str, FileFacts]] = []

    class Rules:
        def match(self, domain, facts):
            seen.append((domain, facts))
            return RuleMatch(rule_id=7, category="finance", subject="chase-bank", tags=("bank",))

    env = Env(tmp_path, rules=Rules())
    try:
        env.drop(PDF, caption="estado chase", trusted=True)  # wave B fix 2: untrusted waits for the lane
        tick(env)
        assert seen and seen[0][0] == "files" and seen[0][1].caption == "estado chase"
        f = only_file(env)
        assert f["status"] == "awaiting_confirm" and f["classified_by"] == "rule:7" and f["confidence"] == 1.0
        assert "proposal" in env.kinds()
        assert exit.decide(env.p, callers.get(env.db, "pilot"), f["file_id"], "accept")["status"] == "filed"
        assert "/finance/chase-bank/" in only_file(env)["final_path"]
    finally:
        env.db.close()


# ---- catalog / index files -------------------------------------------------------------------


def test_fts_ignores_case_and_accents(env):
    env.drop(PDF, name="factura.pdf")
    tick(env)
    fid = only_file(env)["file_id"]
    file_it(env, fid, title="Facturación Telmex octubre")
    pilot = callers.get(env.db, "pilot")
    for q in ("facturacion", "FACTURACIÓN", "telmex octubre", "factura", "finanzas"):
        assert [r["file_id"] for r in catalog.find(env.db, q, pilot.allowed_scopes)] == [fid], q
    assert catalog.find(env.db, "agua", pilot.allowed_scopes) == []
    # FTS syntax in a query is neutralised, never an error
    for q in ("title:x OR *", '"unbalanced', "NEAR(a b)", "-x", ""):
        catalog.find(env.db, q, pilot.allowed_scopes)


def test_sensitive_full_text_is_not_searchable(env):
    env.drop(PDF)
    tick(env)
    fid = only_file(env)["file_id"]
    with env.db.tx() as c:
        c.execute(
            "INSERT INTO file_text (file_id, kind, content) VALUES (?, 'text', 'numero de pasaporte G123')",
            (fid,),
        )
    file_it(env, fid, category="identity", title="Pasaporte")
    pilot = callers.get(env.db, "pilot")
    assert catalog.find(env.db, "pasaporte", pilot.allowed_scopes)  # by title
    assert catalog.find(env.db, "G123", pilot.allowed_scopes) == []  # not by full text


def test_index_files_are_regenerated(env):
    env.drop(PDF)
    tick(env)
    file_it(env, only_file(env)["file_id"], title="Recibo luz")
    env.svc.tick(now=10_000.0)  # past the 5-minute interval
    lib = env.mount / "agent-harbor/personal/library"
    assert "Recibo luz" in (lib / "INDEX.md").read_text()
    assert "Recibo luz" in (lib / "finance/INDEX.md").read_text()
    assert (lib / "finance/INDEX.csv").read_text().splitlines()[
        0
    ] == "date,title,subfolder,tags,file_name,file_id"
    env.drop(PDF + b"2")
    env.svc.tick(now=10_001.0)
    fid2 = env.db.one("SELECT MAX(file_id) AS m FROM file")["m"]
    file_it(env, fid2, category="home", title="Contrato renta")
    env.svc.tick(now=10_002.0)  # inside the interval: not yet
    assert "Contrato renta" not in (lib / "INDEX.md").read_text()
    env.svc.tick(now=20_000.0)
    assert "Contrato renta" in (lib / "INDEX.md").read_text() and (lib / "home/INDEX.csv").exists()
    assert index_files.rebuild(env.p, "personal")  # direct call works too


def test_health_never_touches_the_drive(env):
    env.guard.fail = VolumeUnavailable("gone")
    calls = env.guard.calls
    h = env.svc.health()
    assert h["ok"] and h["schema"] == len(migration_files()) and env.guard.calls == calls


# ---- resource gates --------------------------------------------------------------------------


def test_resource_gates(tmp_path):
    r = {"v": Reading(1, 100.0, 50.0)}
    gate = ResourceGate(tmp_path, probe=lambda: r["v"])
    assert gate.check() == (True, "ok")
    for bad, why in (
        (Reading(2, 100.0, 50.0), "pressure"),
        (Reading(1, 3000.0, 50.0), "swap"),
        (Reading(1, 100.0, 5.0), "disk"),
        (Reading(None, 100.0, 50.0), "probe"),
    ):
        r["v"] = bad
        ok, reason = gate.check()
        assert not ok and why in reason
    with pytest.raises(ResourceBusy):
        with gate.heavy(max_wait_s=0.2, poll_s=0.05):
            pass
    r["v"] = Reading(1, 100.0, 50.0)
    with gate.heavy(max_wait_s=1):
        assert gate.busy
        with pytest.raises(ResourceBusy):  # one heavy step at a time
            with gate.heavy(max_wait_s=0.1):
                pass
    assert not gate.busy


def test_paths_helpers():
    assert paths.safe_name("../../Estado de Cuenta (oct).PDF") == "estado-de-cuenta-oct.pdf"
    assert paths.safe_name(".hidden") == "hidden"
    assert paths.safe_name("") == "file"
    assert paths.slug("Facturación Octubre") == "facturacion-octubre"
    assert paths.meta_path(PurePosixPath("a/b/x_1.pdf")) == PurePosixPath("a/b/x_1.meta.json")
    with pytest.raises(paths.BadPath):
        paths.destination("personal", "finance", None, "2026-01-01", "t", "z" * 64, "pdf")
