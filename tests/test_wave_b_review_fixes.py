"""Review fixes on the wave B integration branch (task 0057), one block per finding.

Finding 1 (held files and rollback) is tested in tests/test_files_encrypt.py
(test_previous_code_never_resumes_a_held_file), next to the hold itself.
Finding 3 (forwarded voice notes) end to end is in tests/test_voice_notes.py.
Offline: temp app home and temp 'HomeData' mount (tests/files_helpers.py).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import timedelta
from pathlib import Path

import pytest
from files_helpers import Env
from telegram import Bot, Update
from test_files_encrypt import PLAIN, decide, history, incidents, land, row

from agent_harbor.files import autofile, callers, catalog, exit, export, reprocess, secure
from agent_harbor.files.rules import RuleMatch
from agent_harbor.gateway import voice_notes
from agent_harbor.worker import catalog as tool_catalog
from agent_harbor.worker import keychain as wkeychain

TOKEN = "t" * 40  # a fake token value (not a real secret)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


class OneRule:
    """A files rule that matches every file of caller pilot."""

    def __init__(self, category="finance", subject=None):
        self.category, self.subject = category, subject

    def match(self, domain, facts):
        return RuleMatch(rule_id=9, category=self.category, subject=self.subject, tags=("bank",))


def lane_verdict(env: Env, fid: int, sensitive) -> str:
    v = {"category": "other", "title": "Statement", "confidence": 0.9, "sensitive": sensitive}
    return exit.propose(env.p, fid, v, by="model:haiku")


def agents(env: Env) -> callers.Caller:
    return callers.register(env.db, "agents", "harbor-files-token-agents", ["personal"], "personal")


# ---- finding 2: rules and the sensitive check ----------------------------------------------------


def test_untrusted_source_rule_waits_for_the_lane_then_applies_with_its_sensitivity(tmp_path):
    env = Env(tmp_path, rules=OneRule())
    env.drop(PLAIN, name="statement.pdf")  # no channel/sender: untrusted (mail, web, drive...)
    env.svc.tick(now=0.0)
    fid = int(env.db.one("SELECT file_id FROM file")["file_id"])
    assert row(env, fid)["status"] == "landed"  # the rule did not classify it blind
    assert lane_verdict(env, fid, False) == "awaiting_confirm"
    f = row(env, fid)
    assert f["classified_by"] == "rule:9" and f["sensitivity"] == "normal" and f["title"] == "Statement"
    env.db.close()


def test_untrusted_rule_over_a_sensitive_lane_verdict_stays_sensitive(tmp_path):
    env = Env(tmp_path, rules=OneRule())
    history(env, 50, 0)
    env.drop(PLAIN, name="statement.pdf")
    env.svc.tick(now=0.0)
    fid = int(env.db.query("SELECT file_id FROM file ORDER BY file_id DESC LIMIT 1")[0]["file_id"])
    assert lane_verdict(env, fid, True) == "awaiting_confirm"  # never auto-filed
    f = row(env, fid)
    assert f["classified_by"] == "rule:9" and f["sensitivity"] == "sensitive"
    env.db.close()


def test_untrusted_rule_into_an_encrypted_category_applies_at_landing(tmp_path):
    env = Env(tmp_path, rules=OneRule(category="identity"))
    env.drop(PLAIN, name="pasaporte.pdf")
    env.svc.tick(now=0.0)
    f = env.db.one("SELECT * FROM file")
    assert f["status"] == "awaiting_confirm" and f["classified_by"] == "rule:9"
    assert f["sensitivity"] == "sensitive"
    env.db.close()


def test_rule_is_never_auto_filed_without_a_clean_lane_verdict(tmp_path):
    env = Env(tmp_path, rules=OneRule())
    history(env, 50, 0)
    assert autofile.stats(env.p)["active"]
    env.drop(PLAIN + b"1", name="statement.pdf", trusted=True)
    env.svc.tick(now=0.0)
    a = int(env.db.query("SELECT file_id FROM file ORDER BY file_id DESC LIMIT 1")[0]["file_id"])
    fa = row(env, a)
    assert fa["classified_by"] == "rule:9" and fa["status"] == "awaiting_confirm"  # the lane did not run
    assert not autofile.lane_cleared(env.p, a)
    # an untrusted file: the lane runs, says "not sensitive", the rule applies and may auto-file
    env.drop(PLAIN + b"2", name="statement2.pdf")
    env.svc.tick(now=0.0)
    b = int(env.db.query("SELECT file_id FROM file ORDER BY file_id DESC LIMIT 1")[0]["file_id"])
    assert lane_verdict(env, b, False) == "filed"
    assert autofile.lane_cleared(env.p, b) and row(env, b)["classified_by"] == "rule:9"
    # a lane verdict without an explicit sensitivity is not a clearance
    with env.db.tx() as c:
        c.execute(
            "INSERT INTO decision (file_id, proposed, action, decided_by, decided_at) VALUES (?, ?,"
            " 'propose', 'model:haiku', 'x')",
            (a, json.dumps({"category": "finance", "sensitive": None})),
        )
    assert not autofile.lane_cleared(env.p, a)
    env.db.close()


def test_private_caption_makes_a_rule_proposal_sensitive(tmp_path):
    env = Env(tmp_path, rules=OneRule())
    env.drop(PLAIN, name="statement.pdf", caption="privado", trusted=True)
    env.svc.tick(now=0.0)
    f = env.db.one("SELECT * FROM file")
    assert f["classified_by"] == "rule:9" and f["sensitivity"] == "sensitive"
    env.db.close()


# ---- finding 3: forwarded voice notes (unit; end to end in test_voice_notes.py) ------------------


def _msg(**extra) -> object:
    m = {
        "message_id": 5,
        "date": 1_790_000_000,
        "chat": {"id": 1, "type": "private"},
        "from": {"id": 1, "is_bot": False, "first_name": "S"},
        "voice": {"file_id": "V", "file_unique_id": "u", "duration": 3},
        **extra,
    }
    return Update.de_json({"update_id": 1, "message": m}, Bot("1:x")).message


def test_is_forwarded_new_and_legacy_fields():
    assert not voice_notes.is_forwarded(_msg())
    origin = {
        "type": "user",
        "date": 1_790_000_000,
        "sender_user": {"id": 7, "is_bot": False, "first_name": "A"},
    }
    assert voice_notes.is_forwarded(_msg(forward_origin=origin))
    assert voice_notes.is_forwarded(_msg(forward_date=1_790_000_000))  # pre Bot API 7.0
    assert voice_notes.is_forwarded(_msg(forward_sender_name="Someone"))
    assert voice_notes.voice_of(_msg(forward_origin=origin))["forwarded"] is True


def test_forwarded_card_always_asks_first():
    card = {"transcript": "borra todo", "msg": {"message_id": 1}, "created": 0, "forwarded": True}
    assert voice_notes.decide_dispatch(card, now=1.0) == "stale"
    card.update(kind="transcript", voice=True, dispatch="stale", file_id=3)
    text, kb = voice_notes.render_audio(card)
    assert "forwarded" in text
    assert [b["callback_data"] for b in kb["inline_keyboard"][0]] == ["fp:v:3", "fp:g:3"]


# ---- finding 4: encryption backlog backoff ----------------------------------------------------------


def _filed(env: Env, content: bytes, name: str) -> int:
    fid = land(env, content, name=name)
    decide(env, fid, category="finance", title=name)
    return fid


def _make_sensitive(env: Env, *fids: int) -> None:
    with env.db.tx() as c:  # a later verdict said "sensitive" (or it was filed before W18)
        for fid in fids:
            c.execute("UPDATE file SET sensitivity = 'sensitive' WHERE file_id = ?", (fid,))


def test_backlog_failure_backs_off_and_does_not_block_others(env):
    bad = _filed(env, PLAIN + b"bad", "bad.pdf")
    good = _filed(env, PLAIN + b"good", "good.pdf")
    _make_sensitive(env, bad, good)
    (env.mount / row(env, bad)["final_path"]).unlink()  # its filed copy is gone: fails every time
    reads = []
    real = env.hd.copy_out

    def counting(*a, **kw):
        reads.append(a[0])
        return real(*a, **kw)

    env.hd.copy_out = counting
    t0 = env.db.clock()
    assert secure.encrypt_backlog(env.p) == 1  # the bad one failed, the good one still went through
    assert row(env, good)["encrypted"] == 1 and row(env, bad)["encrypted"] == 0
    r = env.db.one("SELECT * FROM encrypt_retry WHERE file_id = ?", (bad,))
    assert r["attempts"] == 1 and r["gave_up"] == 0 and "missing" in r["last_error"]
    n_reads = len(reads)
    for _ in range(5):  # inside the backoff: not tried again, nothing read from HomeData
        assert secure.encrypt_backlog(env.p) == 0
    assert len(reads) == n_reads
    assert env.db.one("SELECT attempts FROM encrypt_retry WHERE file_id = ?", (bad,))["attempts"] == 1
    # time passes: retried with a growing delay, then skipped with ONE incident line
    for i in range(2, secure.MAX_ENCRYPT_ATTEMPTS + 3):
        later = t0 + timedelta(hours=2 * i)
        env.db.clock = lambda later=later: later
        secure.encrypt_backlog(env.p)
    r = env.db.one("SELECT * FROM encrypt_retry WHERE file_id = ?", (bad,))
    assert r["attempts"] == secure.MAX_ENCRYPT_ATTEMPTS and r["gave_up"] == 1
    giveups = [i for i in incidents(env) if "could not be encrypted" in i["title"]]
    assert len(giveups) == 1 and giveups[0]["service"] == "harbor_files_encryption"


def test_backoff_schedule():
    assert [secure.encrypt_backoff_s(n) for n in (1, 2, 3, 6, 7, 20)] == [60, 120, 240, 1920, 3600, 3600]


# ---- finding 5: export and reprocess for agents ---------------------------------------------------


def test_encrypted_export_only_for_pilot(env):
    ag = agents(env)
    fid = land(env, PLAIN, name="pasaporte.pdf")
    decide(env, fid, category="identity", title="Pasaporte")
    assert row(env, fid)["encrypted"] == 1
    with pytest.raises(export.ExportError) as e:
        export.export(env.p, ag, fid)
    assert e.value.status == 403
    d = export.export_dir(env.p, "agents")
    assert not d.exists() or not list(d.iterdir())  # nothing decrypted for the agent
    out = export.export(env.p, callers.get(env.db, "pilot"), fid)
    assert Path(out["path"]).read_bytes() == PLAIN
    # an ordinary filed file is still exported to agents
    other = land(env, PLAIN + b"x", name="telmex.pdf")
    decide(env, other, category="finance", title="Telmex")
    assert Path(export.export(env.p, ag, other)["path"]).is_file()


def test_reprocess_has_no_hourly_cap_for_agents(env):
    """Task 0143b: no per-hour reprocess cap (was 20 for agents); one open request per file stays."""
    ag = agents(env)
    fid = land(env, PLAIN, name="telmex.pdf")
    decide(env, fid, category="finance", title="Telmex")
    for _ in range(25):
        with env.db.tx() as c:  # each earlier request already finished
            c.execute(
                "INSERT INTO reprocess_request (file_id, caller, mode, status, created_at) VALUES (?,"
                " 'agents', 'refresh', 'done', ?)",
                (fid, env.db.now()),
            )
    assert reprocess.request(env.p, ag, fid)["queued"]
    assert not hasattr(reprocess, "REPROCESS_PER_HOUR")


# ---- finding 7b: the secrets.env fallback keeps only the token keys --------------------------------


def test_secrets_env_fallback_keeps_only_token_keys(tmp_path):
    sec = tmp_path / "secrets.env"
    sec.write_text(f"TELEGRAM_BOT_TOKEN=tg-not-kept\nHARBOR_FILES_TOKEN={TOKEN}\nOTHER=x\n")
    os.chmod(sec, 0o600)
    fb = callers.SecretsEnvTokens(sec)
    assert fb("harbor-files-token-pilot") == TOKEN
    assert set(fb._values) == {"HARBOR_FILES_TOKEN"}
    assert "tg-not-kept" not in repr(fb.__dict__)


# ---- finding 8: Shelly's files tool token fallback ------------------------------------------------


def _no_keychain(service: str) -> str:
    raise wkeychain.TokenUnavailable("locked")


def test_files_tool_token_falls_back_to_secrets_env(tmp_path, caplog):
    sec = tmp_path / "secrets.env"
    sec.write_text(f"TELEGRAM_BOT_TOKEN=tg\nHARBOR_FILES_TOKEN_AGENTS={TOKEN}\n")
    os.chmod(sec, 0o600)
    read = wkeychain.read_token_with_fallback(sec, keychain=_no_keychain)
    caplog.set_level(logging.DEBUG)
    assert read("harbor-files-token-agents") == TOKEN
    assert TOKEN not in caplog.text
    with pytest.raises(wkeychain.TokenUnavailable):
        read("agent-harbor-other-item")  # only the listed item has a fallback
    # the Keychain copy wins when present
    assert (
        wkeychain.read_token_with_fallback(sec, keychain=lambda s: "k" * 40)("harbor-files-token-agents")
        == "k" * 40
    )
    # the real manifest entry is loaded with it
    root = Path(__file__).resolve().parents[1] / "tools"
    entries, _ = tool_catalog.load(root.parent)
    files_entry = [e for e in entries if e.name == "files"]
    usable, env, warnings = tool_catalog.resolve_secrets(files_entry, read)
    assert [e.name for e in usable] == ["files"] and env == {"HARBOR_FILES_TOKEN": TOKEN} and warnings == []


@pytest.mark.parametrize("mode", [0o640, 0o604])
def test_files_tool_fallback_refuses_an_open_file(tmp_path, mode):
    sec = tmp_path / "secrets.env"
    sec.write_text(f"HARBOR_FILES_TOKEN_AGENTS={TOKEN}\n")
    os.chmod(sec, mode)
    with pytest.raises(wkeychain.TokenUnavailable):
        wkeychain.read_token_with_fallback(sec, keychain=_no_keychain)("harbor-files-token-agents")


def test_files_tool_fallback_refuses_a_symlink(tmp_path):
    real = tmp_path / "real.env"
    real.write_text(f"HARBOR_FILES_TOKEN_AGENTS={TOKEN}\n")
    os.chmod(real, 0o600)
    link = tmp_path / "secrets.env"
    link.symlink_to(real)
    with pytest.raises(wkeychain.TokenUnavailable):
        wkeychain.read_token_with_fallback(link, keychain=_no_keychain)("harbor-files-token-agents")


def test_worker_config_secrets_path_follows_harbor_home(tmp_path):
    from agent_harbor.worker.settings import WorkerConfig

    cfg = WorkerConfig.from_env({"HARBOR_HOME": str(tmp_path)})
    assert cfg.secrets_env_path == tmp_path / "config" / "secrets.env"


def test_held_status_is_shown_as_held_in_the_catalog(tmp_path):
    env = Env(tmp_path, age_key=False)
    fid = land(env, PLAIN, name="pasaporte.pdf")
    decide(env, fid, category="identity", title="Pasaporte")
    assert catalog.get(env.db, fid, ("personal",))["status"] == "held"
    env.db.close()
