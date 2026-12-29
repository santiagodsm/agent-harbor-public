"""W18 (task 0052): age encryption at rest, hold without a key, decryption for [Send], auto-file
threshold, the filing digest and /reprocess.

Offline: temp app home and temp 'HomeData' mount (tests/files_helpers.py). `age` is not installed
on the build Mac, so a stand-in binary with age's command line is used (files_helpers.FAKE_AGE);
the real round trip with a real key is the `live` test at the end (needs `age` + `age-keygen`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from files_helpers import FAKE_IDENTITY, FAKE_RECIPIENT, WRONG_IDENTITY, Env
from test_files_lanes import FakeTools, answer, drop, good_verdict, pending_files
from test_matters import World

from agent_harbor.files import autofile, callers, crypto, exit, export, reprocess
from agent_harbor.files.lanes import tools
from agent_harbor.files.lanes.runner import staging_root

SECRET = b"%PDF-1.4\n" + b"PASSPORT NUMBER G1234567 very secret\n" * 40
PLAIN = b"%PDF-1.4\n" + b"telmex factura octubre\n" * 40


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def land(env: Env, content: bytes, **kw) -> int:
    env.drop(content, **kw)
    env.svc.tick(now=0.0)
    return int(env.db.query("SELECT file_id FROM file ORDER BY file_id DESC LIMIT 1")[0]["file_id"])


def decide(env: Env, fid: int, **fields) -> dict:
    return exit.decide(env.p, callers.get(env.db, "pilot"), fid, "change", fields)


def row(env: Env, fid: int):
    return env.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))


def no_plaintext_on_mount(env: Env, marker: bytes) -> bool:
    return all(marker not in p.read_bytes() for p in env.mount.rglob("*") if p.is_file())


def crypt_dirs(env: Env) -> list[Path]:
    d = env.home / "staging" / "crypt"
    return list(d.iterdir()) if d.is_dir() else []


def incidents(env: Env) -> list[dict]:
    d = env.home / "spool" / "incidents"
    return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))] if d.is_dir() else []


# ---- what is encrypted --------------------------------------------------------------------------


def test_requires_encryption_rules():
    r = crypto.requires_encryption
    assert r("sensitive", "finance", "chase-bank")
    assert r("normal", "identity", None) and r("normal", "health", "dr-lopez")
    assert r("normal", "finance", "taxes")
    assert not r("normal", "finance", "chase-bank") and not r("normal", "finance", None)
    assert not r("normal", "home", "taxes")  # only finance/taxes, not any "taxes" subfolder


def test_recipient_file_validation(tmp_path):
    bin_ = tmp_path / "age"
    bin_.write_text("#!/bin/sh\n")
    os.chmod(bin_, 0o755)
    rec = tmp_path / "rec.txt"
    a = crypto.Age(rec, "agent-harbor-files-age-identity", bin_)
    assert "not set up" in a.status()  # no file
    rec.write_text("# only a comment\n")
    os.chmod(rec, 0o600)
    assert "not set up" in a.status()
    rec.write_text("age1notakey\n")
    assert "not an age1 key" in a.status()
    rec.write_text(FAKE_RECIPIENT + "\n")
    assert a.status() is None and a.recipients() == [FAKE_RECIPIENT]
    os.chmod(rec, 0o666)  # anyone could swap the key: refused
    assert "writable by others" in a.status()
    os.chmod(rec, 0o600)
    assert "not installed" in crypto.Age(rec, "x-item", tmp_path / "missing-age").status()


# ---- encrypted filing ---------------------------------------------------------------------------


def test_identity_file_is_filed_encrypted_and_never_in_clear(env):
    fid = land(env, SECRET, name="Pasaporte.pdf")
    assert decide(env, fid, category="identity", title="Pasaporte")["status"] == "filed"
    f = row(env, fid)
    assert f["encrypted"] == 1 and f["final_path"].endswith(".pdf.age")
    stored = env.mount / f["final_path"]
    data = stored.read_bytes()
    assert data.startswith(crypto.AGE_HEADER) and f["stored_sha256"] == sha(data)
    assert f["sha256"] == sha(SECRET)  # the plaintext hash stays the identity of the file
    files = env.mount_files()
    assert any(p.endswith(".pdf.meta.json.age") for p in files)
    assert not any(p.endswith(".meta.json") for p in files)  # no clear sidecar
    assert not any("/inbox/" in p for p in files if "_trash" not in p)  # inbox copy removed
    assert no_plaintext_on_mount(env, b"G1234567") and no_plaintext_on_mount(env, b"Pasaporte")
    assert crypt_dirs(env) == []  # the plaintext work dir is gone
    filed = [e for e in env.events() if e["kind"] == "filed"][0]
    assert filed["encrypted"] is True


def test_finance_taxes_is_encrypted_other_finance_is_not(env):
    a = land(env, SECRET, name="w2.pdf")
    decide(env, a, category="finance", subject="taxes", title="W2 2025")
    b = land(env, PLAIN, name="telmex.pdf")
    decide(env, b, category="finance", subject="telmex", title="Telmex")
    fa, fb = row(env, a), row(env, b)
    assert fa["encrypted"] == 1 and fa["sensitivity"] == "sensitive"
    assert fb["encrypted"] == 0 and fb["final_path"].endswith(".pdf")
    assert (env.mount / fb["final_path"]).read_bytes() == PLAIN


def test_no_key_holds_in_the_inbox_and_files_when_the_key_appears(tmp_path):
    env = Env(tmp_path, age_key=False)
    fid = land(env, SECRET, name="Pasaporte.pdf")
    assert decide(env, fid, category="identity", title="Pasaporte")["status"] == "held"
    f = row(env, fid)
    # review fix wave B (1): held = `failed` + hold_reason, never `filing` (older code resumes those)
    assert f["hold_reason"] == crypto.HOLD_REASON and f["status"] == "failed"
    assert (env.mount / f["inbox_path"]).read_bytes() == SECRET  # stays in the inbox, untouched
    assert not any("/library/" in p for p in env.mount_files())  # nothing filed, in clear or not
    for _ in range(3):
        env.svc.tick(now=0.0)  # held files are not retried while the key is missing
    assert [e["kind"] for e in env.events()].count("held") == 1
    inc = incidents(env)
    assert len(inc) == 1 and inc[0]["service"] == "harbor_files_encryption"
    assert inc[0]["severity"] == "warning"
    assert env.svc.health()["encryption"] == {
        "ready": False,
        "reason": "the encryption key is not set up yet (no age public key)",
        "held": 1,
    }
    assert autofile.digest(env.p, ("personal",), None)["held"] == 1
    # The owner sets up the key: the next tick files it, encrypted
    env.age_recipients.write_text(FAKE_RECIPIENT + "\n")
    os.chmod(env.age_recipients, 0o600)
    env.svc.tick(now=0.0)
    f = row(env, fid)
    assert f["status"] == "filed" and f["encrypted"] == 1 and f["hold_reason"] is None
    assert no_plaintext_on_mount(env, b"G1234567")
    assert [i["kind"] for i in incidents(env)] == ["alert", "fixed"]
    from agent_harbor import incidents as inc_mod

    for path in (env.home / "spool" / "incidents").glob("*.json"):  # the coordinator accepts them
        ev = inc_mod.parse_event(path.read_bytes())
        assert ev.dedupe_key == "harbor_files_encryption" and ev.kind in ("alert", "fixed")
    env.db.close()


# The resume query of the previous main (3ef4a8a, files/service.py tick), copied verbatim: after a
# rollback that code runs it every tick and files whatever it returns IN CLEAR (it has no
# encryption). A held file must never be in its result.
OLD_RESUME_SQL_3EF4A8A = "SELECT file_id FROM file WHERE status = 'filing' ORDER BY updated_at LIMIT 20"
# 3ef4a8a's other entry points that could move a file towards filing: exit.DECIDABLE (a human
# decision) and the lanes' `landed` pick-up; a held file must match none of them either.
OLD_DECIDABLE_3EF4A8A = ("landed", "processing", "proposed", "awaiting_confirm")


def test_previous_code_never_resumes_a_held_file(tmp_path):
    """Review fix wave B (1): rollback safety for held sensitive files."""
    env = Env(tmp_path, age_key=False)
    fid = land(env, SECRET, name="Pasaporte.pdf")
    assert decide(env, fid, category="identity", title="Pasaporte")["status"] == "held"
    old_pick = [int(r["file_id"]) for r in env.db.query(OLD_RESUME_SQL_3EF4A8A)]
    assert fid not in old_pick
    st = row(env, fid)["status"]
    assert st not in OLD_DECIDABLE_3EF4A8A and st != "landed"
    # the 0001 CHECK already allows it (no rebuild), and callers see it as `held`
    from agent_harbor.files import catalog

    assert catalog.get(env.db, fid, ("personal",))["status"] == "held"
    assert env.svc.health()["counts"].get("held") == 1 and "failed" not in env.svc.health()["counts"]
    # a reprocess of a held file is refused (it would put it back in the lanes)
    with pytest.raises(reprocess.ReprocessError):
        reprocess.request(env.p, callers.get(env.db, "pilot"), fid)
    # a row held by the earlier wave B build (still `filing`) is moved out of `filing` at start
    with env.db.tx() as c:
        c.execute("UPDATE file SET status = 'filing' WHERE file_id = ?", (fid,))
    env.svc.start()
    env.svc.stop()
    assert fid not in [int(r["file_id"]) for r in env.db.query(OLD_RESUME_SQL_3EF4A8A)]
    assert row(env, fid)["status"] == "failed"
    env.db.close()


def test_missing_age_binary_holds_too(tmp_path):
    env = Env(tmp_path)
    env.age_bin.unlink()
    fid = land(env, SECRET)
    decide(env, fid, category="health", title="Laboratorio")
    assert row(env, fid)["hold_reason"] == crypto.HOLD_REASON
    assert "not installed" in env.svc.health()["encryption"]["reason"]
    env.db.close()


def test_resume_after_a_crash_keeps_the_first_ciphertext(env, monkeypatch):
    fid = land(env, SECRET)
    real_unlink = env.hd.unlink

    def drive_gone(rel):
        raise exit.DriveUnavailable("test")  # the drive stops answering right before the inbox delete

    monkeypatch.setattr(env.hd, "unlink", drive_gone)
    assert decide(env, fid, category="identity", title="Pasaporte")["status"] == "filing"
    first = row(env, fid)["stored_sha256"]
    assert first and (env.mount / row(env, fid)["final_path"]).is_file()
    monkeypatch.setattr(env.hd, "unlink", real_unlink)
    env.restart()
    env.p.age.keychain = env.keychain
    env.svc.tick(now=0.0)
    f = row(env, fid)
    assert f["status"] == "filed" and f["stored_sha256"] == first  # not encrypted a second time
    assert sha((env.mount / f["final_path"]).read_bytes()) == first


def test_age_failure_never_files_in_clear(env, monkeypatch):
    fid = land(env, SECRET)

    def broken(*a, **k):
        raise crypto.CryptoError("age failed: test")

    monkeypatch.setattr(env.p.age, "encrypt_file", broken)
    assert decide(env, fid, category="identity")["status"] == "filing"
    f = row(env, fid)
    assert "age failed" in f["last_error"] and not any("/library/" in p for p in env.mount_files())
    assert crypt_dirs(env) == []


# ---- decryption for [Send] ----------------------------------------------------------------------


def test_send_decrypts_on_the_internal_disk_with_the_keychain_key(env):
    fid = land(env, SECRET)
    decide(env, fid, category="identity", title="Pasaporte")
    pilot = callers.get(env.db, "pilot")
    out = export.export(env.p, pilot, fid)
    path = Path(out["path"])
    assert path.read_bytes() == SECRET and path.is_relative_to(env.cfg.spool_out)
    assert env.keychain.calls == [env.cfg.age_identity_item]
    assert crypt_dirs(env) == [] and not list(env.home.rglob(".identity"))
    path.unlink()
    # no key in the Keychain: "not available yet", nothing copied, no prompt
    env.keychain.value = None
    with pytest.raises(export.ExportError, match="not available yet") as e:
        export.export(env.p, pilot, fid)
    assert e.value.status == 409 and not path.exists()
    # a key that is not the right one: age refuses, the caller gets an error, nothing left behind
    env.keychain.value = WRONG_IDENTITY
    with pytest.raises(export.ExportError, match="could not decrypt") as e:
        export.export(env.p, pilot, fid)
    assert e.value.status == 500 and crypt_dirs(env) == [] and not path.exists()
    env.keychain.value = "not-a-key"
    with pytest.raises(export.ExportError, match="not available yet"):
        export.export(env.p, pilot, fid)


def test_keychain_reader_never_waits(monkeypatch):
    calls = {}

    def fake_run(argv, **kw):
        calls.update(kw, argv=argv)
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(crypto.subprocess, "run", fake_run)
    assert crypto.keychain_secret("agent-harbor-files-age-identity") is None
    assert calls["argv"][:2] == [crypto.SECURITY, "find-generic-password"]
    assert calls["timeout"] <= 10 and calls["stdin"] is subprocess.DEVNULL
    assert crypto.keychain_secret("bad item; rm") is None  # never passed to security


# ---- filed in clear before W18 -> encrypted -----------------------------------------------------


def test_backlog_encrypts_files_stored_in_clear(env):
    fid = land(env, PLAIN, name="lab.pdf")
    decide(env, fid, category="finance", title="Lab bill")
    f = row(env, fid)
    clear = env.mount / f["final_path"]
    side = clear.with_name(clear.stem + ".txt")
    side.write_text("telmex factura octubre")
    with env.db.tx() as c:  # a later verdict said "sensitive" (or it was filed before W18)
        c.execute("UPDATE file SET sensitivity = 'sensitive' WHERE file_id = ?", (fid,))
        c.execute(
            "INSERT INTO derived (file_id, kind, path, processor, processor_version, created_at)"
            " VALUES (?, 'text', ?, 'x', '1', 'now')",
            (fid, str(PurePosixPath(f["final_path"]).with_name(clear.stem + ".txt"))),
        )
    env.svc.tick(now=0.0)
    f = row(env, fid)
    assert f["encrypted"] == 1 and f["final_path"].endswith(".pdf.age")
    assert not clear.exists() and not side.exists()
    assert not clear.with_name(clear.stem + ".meta.json").exists()
    assert no_plaintext_on_mount(env, b"telmex")
    assert env.svc.tick(now=0.0).get("encrypted") == 0  # done once


def test_stale_crypt_dirs_are_pruned(env):
    d = crypto.work_dir(env.home, 7, "e")
    (d / "plain").write_bytes(b"left by a crash")
    assert crypto.prune_stale(env.home, max_age_s=3600) == 0  # fresh: maybe in use
    assert crypto.prune_stale(env.home, max_age_s=0) == 1 and not d.exists()


# ---- auto-file threshold (FP decision 8) --------------------------------------------------------


def history(env: Env, accepted: int, changed: int, by: str = "model:haiku") -> None:
    """Decision history on one dummy file: proposals by `by`, then human accept/change."""
    fid = land(env, b"%PDF-1.4 history " + os.urandom(8))
    with env.db.tx() as c:
        for action in ["accept"] * accepted + ["change"] * changed:
            c.execute(
                "INSERT INTO decision (file_id, proposed, action, decided_by, decided_at) VALUES (?, '{}',"
                " 'propose', ?, 'x')",
                (fid, by),
            )
            c.execute(
                "INSERT INTO decision (file_id, proposed, final, action, decided_by, decided_at) VALUES"
                " (?, '{}', '{}', ?, 'human:pilot', 'x')",
                (fid, action),
            )


def propose(env: Env, fid: int, **v) -> str:
    verdict = {"category": "finance", "title": "Telmex octubre", "confidence": 0.9, **v}
    return exit.propose(env.p, fid, verdict, by="model:haiku")


def test_threshold_math(env):
    history(env, 49, 0)
    assert autofile.stats(env.p)["active"] is False  # under 50 confirmed
    history(env, 1, 0)
    assert autofile.stats(env.p)["active"] is True
    history(env, 0, 6)  # last 50: 44 accepted = 88%
    s = autofile.stats(env.p)
    assert s["confirmed"] == 56 and s["window"] == 50 and s["accepted"] == 44 and s["active"] is False


def test_catalog_only_proposals_do_not_count(env):
    history(env, 60, 0, by="lane:local")
    assert autofile.stats(env.p)["confirmed"] == 0


def test_auto_files_a_confident_ordinary_file(env):
    history(env, 50, 0)
    fid = land(env, PLAIN, name="telmex.pdf")
    assert propose(env, fid) == "filed"
    f = row(env, fid)
    assert f["status"] == "filed"
    d = env.db.query("SELECT action, decided_by FROM decision WHERE file_id = ? ORDER BY decision_id", (fid,))
    assert [(r["action"], r["decided_by"]) for r in d] == [("propose", "model:haiku"), ("accept", "auto")]
    kinds = [e["kind"] for e in env.events() if e["file_id"] == fid]
    assert "proposal" not in kinds and "filed" in kinds
    filed = [e for e in env.events() if e["file_id"] == fid and e["kind"] == "filed"][0]
    assert filed["auto"] is True
    # auto decisions are no feedback: the count is unchanged
    assert autofile.stats(env.p)["confirmed"] == 50
    # the digest lists it, for the caller's scopes only
    dg = autofile.digest(env.p, ("personal", "project:*"), None)
    assert [a["file_id"] for a in dg["auto_filed"]] == [fid] and dg["auto_filed"][0]["where"] == "finance"
    assert autofile.digest(env.p, ("family/shared",), None)["auto_filed"] == []


@pytest.mark.parametrize(
    "over, why",
    [
        ({"confidence": 0.84}, "low confidence"),
        ({"category": "identity"}, "sensitive category"),
        ({"sensitive": True}, "sensitive verdict"),
        ({"subject": "telmex"}, "new subfolder"),
        ({"category": "finance", "subject": "taxes"}, "always encrypted"),
    ],
)
def test_auto_file_exceptions_still_ask(env, over, why):
    history(env, 50, 0)
    fid = land(env, PLAIN)
    assert propose(env, fid, **over) == "awaiting_confirm", why
    assert "proposal" in [e["kind"] for e in env.events() if e["file_id"] == fid]


def test_known_subfolder_auto_files_and_switch_off_asks(tmp_path):
    env = Env(tmp_path)
    history(env, 50, 0)
    a = land(env, PLAIN)
    decide(env, a, category="finance", subject="telmex")  # the subfolder now exists
    b = land(env, PLAIN + b"2")
    assert propose(env, b, subject="telmex") == "filed"
    env.db.close()
    env2 = Env(tmp_path / "two", auto_file=False)
    history(env2, 50, 0)
    c = land(env2, PLAIN)
    assert propose(env2, c) == "awaiting_confirm"
    env2.db.close()


def test_digest_lines():
    lines = autofile.digest_lines(
        {
            "auto_filed": [{"title": "Telmex octubre", "where": "finance/telmex"}],
            "auto_filed_total": 3,
            "held": 2,
            "pending_over_3_days": 1,
        }
    )
    assert lines[0][0] == "Filed automatically" and lines[0][1][-1] == "- and 2 more (/files)"
    assert "encryption key" in lines[1][1][0] and "/inbox" in lines[1][1][1]
    assert autofile.digest_lines({"auto_filed": [], "held": 0}) == []


class FilesStub:
    configured = True

    def __init__(self, answer=None, fail=False):
        self.answer, self.fail, self.calls = answer, fail, []

    async def digest(self, since=None):
        self.calls.append(since)
        if self.fail:
            raise RuntimeError("down")
        return self.answer


async def test_files_part_is_folded_into_the_0730_digest(tmp_path):
    w = World(tmp_path)
    stub = FilesStub({"auto_filed": [{"title": "Telmex octubre", "where": "finance/telmex"}], "held": 1})
    w.h.gw.files.client = stub
    w.h.clock.t = datetime(2026, 10, 29, 13, 31, tzinfo=UTC)  # 07:31 Denver, no matters at all
    await w.desk.deliver()
    digests = [s for s in w.bot.sent() if "Digest," in s["text"]]
    assert len(digests) == 1 and stub.calls == [None]
    text = digests[0]["text"]
    assert "Filed automatically:" in text and "Telmex octubre -> finance/telmex" in text
    assert "encryption key" in text
    assert w.db.one("SELECT items FROM matter_digest")["items"] == 2
    out = await w.cmd("/digest")  # on demand too
    assert "Filed automatically" in out["text"]


async def test_digest_goes_out_without_the_files_part_when_the_service_is_down(tmp_path):
    w = World(tmp_path)
    w.h.gw.files.client = FilesStub(fail=True)
    w.h.clock.t = datetime(2026, 10, 29, 13, 31, tzinfo=UTC)
    await w.desk.deliver()  # never raises
    assert w.db.one("SELECT items FROM matter_digest")["items"] == 0


# ---- /reprocess ---------------------------------------------------------------------------------


def test_reprocess_lane_mode_requeues_a_waiting_file(env, monkeypatch):
    fid = land(env, PLAIN)
    propose(env, fid, confidence=0.5)
    started = []
    monkeypatch.setattr(env.svc.lanes, "start", lambda f: started.append(f) or "requested")
    pilot = callers.get(env.db, "pilot")
    q = reprocess.request(env.p, pilot, fid)
    assert q["mode"] == "lane"
    assert reprocess.request(env.p, pilot, fid)["request_id"] == q["request_id"]  # idempotent
    with pytest.raises(reprocess.ReprocessError) as e:
        reprocess.request(env.p, callers.get(env.db, "family"), fid)
    assert e.value.status == 404
    env.svc.tick(now=0.0)
    assert started == [fid] and row(env, fid)["status"] == "landed"
    r = env.db.one("SELECT * FROM reprocess_request")
    assert r["status"] == "done" and r["finished_at"]


def test_reprocess_refuses_states_with_nothing_to_do(env):
    fid = land(env, b"just some notes\n" * 5, name="notes.txt")
    decide(env, fid, category="notes")
    with pytest.raises(reprocess.ReprocessError, match="no lane"):
        reprocess.request(env.p, callers.get(env.db, "pilot"), fid)


@pytest.fixture
def lenv(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "pdftotext_bin", lambda: "/opt/homebrew/bin/pdftotext")
    e = Env(tmp_path, lanes=True)
    e.fake = FakeTools(pdf_text=("Pasaporte Sam Rivera " * 20 + "\f") * 2)
    e.svc.lanes.runner = e.fake
    yield e
    e.db.close()


def test_reprocess_refresh_of_an_encrypted_file_updates_it_in_place(lenv):
    env = lenv
    drop(env, SECRET, name="pasaporte.pdf")
    env.svc.tick()
    answer(env, verdict=good_verdict(category="identity", subfolder="", title="Pasaporte", sensitive=True))
    env.svc.tick()
    exit.decide(env.p, callers.get(env.db, "pilot"), 1, "accept")
    f = row(env, 1)
    assert f["status"] == "filed" and f["encrypted"] == 1
    path_before = f["final_path"]
    q = reprocess.request(env.p, callers.get(env.db, "pilot"), 1)
    assert q["mode"] == "refresh"
    env.svc.tick()
    (req_file,) = pending_files(env)
    req = json.loads(req_file.read_text())
    staged = staging_root(env.home) / "1"
    assert (staged / "original.pdf").read_bytes() == SECRET  # decrypted on the internal disk only
    assert env.db.one("SELECT purpose FROM enrich_request WHERE request_id = ?", (req["request_id"],))[0] == (
        "refresh"
    )
    answer(env, req, verdict=good_verdict(category="identity", subfolder="", title="Pasaporte 2031"))
    env.svc.tick()
    f = row(env, 1)
    assert f["status"] == "filed" and f["final_path"] == path_before
    assert f["title"].startswith("Pasaporte 2031")
    assert f["sensitivity"] == "sensitive" and env.db.one("SELECT COUNT(*) FROM file_text")[0] == 0
    assert "reprocessed" in env.kinds() and not staged.exists()
    assert no_plaintext_on_mount(env, b"G1234567")
    # without the private key the refresh of an encrypted file is "not available yet"
    env.keychain.value = None
    reprocess.request(env.p, callers.get(env.db, "pilot"), 1)
    env.svc.tick()
    r = env.db.one("SELECT * FROM reprocess_request ORDER BY request_id DESC LIMIT 1")
    assert r["status"] == "failed" and "not available yet" in r["reason"]


# ---- real age (live: needs `age` and `age-keygen` on this machine) ------------------------------


@pytest.mark.live
def test_real_age_round_trip(tmp_path):
    age, keygen = shutil.which("age"), shutil.which("age-keygen")
    if not age or not keygen:
        pytest.skip("age is not installed")
    out = subprocess.run([keygen], capture_output=True, text=True, check=True).stdout
    ident = next(line for line in out.splitlines() if line.startswith("AGE-SECRET-KEY-1"))
    pub = subprocess.run([keygen, "-y"], input=ident + "\n", capture_output=True, text=True, check=True)
    rec = tmp_path / "rec.txt"
    rec.write_text(pub.stdout.strip() + "\n")
    os.chmod(rec, 0o600)
    a = crypto.Age(rec, "agent-harbor-files-age-identity", Path(age), keychain=lambda item, t: ident)
    assert a.status() is None
    src, enc, dec = tmp_path / "p", tmp_path / "c", tmp_path / "w" / "d"
    dec.parent.mkdir()
    src.write_bytes(SECRET)
    a.encrypt_file(src, enc, len(SECRET))
    (tmp_path / "w" / "c").write_bytes(enc.read_bytes())
    a.decrypt_file(tmp_path / "w" / "c", dec, len(SECRET))
    assert dec.read_bytes() == SECRET and not (tmp_path / "w" / ".identity").exists()
    assert a.encrypt_bytes(b"meta").startswith(crypto.AGE_HEADER)
    assert FAKE_IDENTITY != ident


def test_key_check_command(tmp_path, monkeypatch, capsys):
    from files_helpers import Keychain, install_fake_age

    from agent_harbor.files import __main__ as cli
    from agent_harbor.files.settings import FilesConfig

    bin_, rec = install_fake_age(tmp_path / "a")
    cfg = FilesConfig(home=tmp_path / "home", age_bin=bin_, age_recipients=rec)
    monkeypatch.setattr(
        crypto.Age, "from_config", classmethod(lambda c, cfg: c(rec, "item-x", bin_, keychain=Keychain()))
    )
    assert cli.key_check(cfg) == 0 and "PASS" in capsys.readouterr().out
    monkeypatch.setattr(
        crypto.Age,
        "from_config",
        classmethod(lambda c, cfg: c(rec, "item-x", bin_, keychain=Keychain(WRONG_IDENTITY))),
    )
    assert cli.key_check(cfg) == 1 and "FAIL" in capsys.readouterr().out
    assert not list((tmp_path / "home").rglob(".identity"))
