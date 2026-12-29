"""Task 0070: the owner's profile, learned from his Sent mail and his corrections (OPERATIONS 35).

Covers what can break or touches safety:
- the profile store: seed once (approved by default, recorded), versions never edited, approval
  bound to the exact change and to the owner's own tap, undo as a new version, no secrets or
  addresses or long numbers in any line, size caps;
- the Sent reader: Gmail Sent via the labels table, iCloud `Sent Messages`, only messages FROM
  the owner addresses, only allowlisted accounts, quotes/forwards/signatures stripped, no
  recipient address leaves the child, sampling caps;
- the learning session is restricted like triage (no tools, schema out, prompt on stdin) and its
  output is checked (no message copies, no identity section); results are PROPOSALS only;
- the learning job end to end through the coordinator (lease, report, budget row, cursor);
- corrections from the email card ([Change] / a reply / Reject) and from chat (engine tool);
- /profile, the weekly review cards, and the profile in session instructions and triage.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness, msg_update
from test_ask_tool import btn, callback, message, parked_task, the_ask
from test_chat_mail_send import ask_body
from test_email_path import Claude
from test_mail_store import ACC, OTHER, Store

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.connectors import mail_store as MS
from agent_harbor.coordinator.main import seed_profile
from agent_harbor.engine import act, profile_admin
from agent_harbor.engine import ops as O
from agent_harbor.engine import review as RV
from agent_harbor.engine import style as ST
from agent_harbor.engine import triage as T
from agent_harbor.engine.scheduler import Engine
from agent_harbor.engine.store import EngineStore
from agent_harbor.gateway import rules_command as RC
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import engine_profile as EP
from agent_harbor.worker import runner_claude

ICL = "C1C1C1C1-0000-4000-8000-00000000000C"  # an iCloud-style account (Sent Messages stored directly)
ME = "me@example.com"
ME_WORK = "me@work.example"
NOW = 1_800_000_000
DAY = 86400


def seeded(tmp_path) -> Harness:
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed("owner", AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    return h


def store(h) -> PF.ProfileStore:
    return PF.ProfileStore(h.db)


# ---- the store: seed, lines, caps -----------------------------------------------------------------------


def test_seed_is_valid_written_once_and_recorded_as_his_own_instructions(tmp_path):
    h = Harness(tmp_path)
    assert seed_profile(h.db, h.cfg) == 1
    assert seed_profile(h.db, h.cfg) is None  # later starts change nothing
    v = store(h).current("owner")
    assert v["source"] == "seed" and v["approved_by"] == PF.SEED_APPROVER and v["parent_id"] is None
    change = json.loads(v["change"])
    assert change["seed"] is True and change["sources"][0]["path"]== "harbor.toml"
    assert h.db.one("SELECT COUNT(*) FROM audit_event WHERE operation='profile.seed'")[0] == 1
    content = json.loads(v["content"])
    assert 'English emails: sign "Sam Rivera."' in content["signoffs"]
    assert "No em dashes." in content["dont"]
    assert "Plain Spanish." in content["voice_es"]
    assert h.db.one("SELECT telegram_user_id FROM profile_person WHERE person='owner'")[0] == AUTH
    # versions are never edited: the table has no update path in the store; the seed stays v1
    assert O.PROFILE_SECTIONS == PF.SECTION_KEYS


@pytest.mark.parametrize(
    "line",
    [
        "My password is hunter2",
        "Bank account number 1234 5678 9012",
        "Write to ana@example.com for school things",
        "See https://example.com/x for the style guide",
        "Token sk1234567890abcdefXYZ",
        "Call +52 55 1234 5678",
        "x",
        "a" * 301,
        "two​lines",
    ],
)
def test_lines_never_hold_secrets_addresses_links_or_long_numbers(line):
    with pytest.raises(PF.ProfileError):
        PF.check_line(line)


def test_changes_apply_exactly_and_respect_the_caps():
    c = PF.normalize(profile_seed.SEED)
    c2 = PF.apply_change(c, "add", "chat", "Short replies, often one line.")
    assert c2["chat"][-1] == "Short replies, often one line." and "Short replies" not in str(c["chat"])
    with pytest.raises(PF.ProfileError, match="already"):
        PF.apply_change(c2, "add", "chat", "short replies, often one line")
    c3 = PF.apply_change(c2, "remove", "dont", "", "No em dashes")
    assert "No em dashes." not in c3["dont"]
    with pytest.raises(PF.ProfileError, match="no single line"):
        PF.apply_change(c3, "remove", "dont", "", "No em dashes")
    with pytest.raises(PF.ProfileError, match="unknown section"):
        PF.apply_change(c, "add", "passwords", "x y z")
    big = PF.normalize({})
    for i in range(PF.MAX_LINES_PER_SECTION):
        big = PF.apply_change(big, "add", "do", f"Rule number {i} about writing style")
    with pytest.raises(PF.ProfileError, match="more than"):
        PF.apply_change(big, "add", "do", "One more rule")
    total = {k: [f"{k} line {i} " + "w" * 250 for i in range(20)] for k in PF.SECTION_KEYS}
    with pytest.raises(PF.ProfileError, match="larger than"):
        PF.check_content(total)


def test_compact_form_is_capped_and_keeps_the_writing_rules_first():
    c = {k: [f"{k} rule {i} " + "word " * 50 for i in range(10)] for k in PF.SECTION_KEYS}
    out = PF.render_compact(c)
    assert len(out) <= PF.COMPACT_MAX_CHARS + 200 and "(cut for size" in out
    assert out.startswith("Sign-offs:")
    w = PF.writing_block(c)
    assert len(w) <= PF.WRITING_MAX_CHARS + 200 and "Identity" not in w
    block = PF.session_block("owner", 7, PF.normalize(profile_seed.SEED))
    assert "Owner's profile (version 7)" in block and "profile_propose" in block
    assert len(block) < PF.COMPACT_MAX_CHARS + 800


# ---- proposals, approval, undo ------------------------------------------------------------------------


async def test_proposal_needs_his_tap_bound_to_the_exact_change_and_undo_restores(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    s = store(h)
    pid, note = s.propose(
        "owner",
        "add",
        "chat",
        "Short replies, often one line.",
        reason="Seen in many sent emails",
        source="sent_mail",
        support=6,
        created_by="job:1",
    )
    assert note == "proposed" and s.current("owner")["version_id"] == 1  # nothing applied yet
    assert s.propose(
        "owner", "add", "chat", "Short replies, often one line.", source="sent_mail", created_by="job:1"
    ) == (pid, "already proposed")
    row = s.proposal(pid)
    s.post_card(row, AUTH, None, None)
    out = h.db.one("SELECT text, reply_markup FROM outbound_message WHERE kind='profile:card'")
    assert "Short replies, often one line." in out["text"] and "seen 6 times" in out["text"]
    approve = btn(out["reply_markup"], "Approve")
    # a stranger, a group chat or a wrong hash: refused, audited, nothing changes
    assert not s.decide(pid, True, STRANGER, STRANGER, "private", approve.split(":")[-1]).ok
    assert not s.decide(pid, True, AUTH, -100, "supergroup", approve.split(":")[-1]).ok
    assert not s.decide(pid, True, AUTH, AUTH, "private", "0" * 12).ok
    assert (
        h.db.one("SELECT COUNT(*) FROM audit_event WHERE operation='profile.approve' AND result='refused'")[0]
        == 3
    )
    await h.gw.handle_update(callback(h, approve, user=STRANGER))
    assert s.current("owner")["version_id"] == 1
    # The owner's tap applies it as version 2
    await h.gw.handle_update(callback(h, approve))
    v2 = s.current("owner")
    assert v2["version_id"] == 2 and v2["source"] == "proposal" and v2["approved_by"] == f"telegram:{AUTH}"
    assert "Short replies, often one line." in json.loads(v2["content"])["chat"]
    assert s.proposal(pid)["status"] == "approved" and s.proposal(pid)["version_id"] == 2
    await h.gw.handle_update(callback(h, approve))  # single use
    assert s.current("owner")["version_id"] == 2
    # [Undo] on the confirmation: a new version with the content of version 1
    conf = h.db.query("SELECT reply_markup FROM outbound_message WHERE text LIKE '%Applied:%'")
    undo = btn(conf[-1]["reply_markup"], "Undo")
    await h.gw.handle_update(callback(h, undo))
    v3 = s.current("owner")
    assert v3["version_id"] == 3 and v3["source"] == "undo"
    assert json.loads(v3["content"]) == json.loads(s.history("owner", 3)[-1]["content"])
    assert (
        v3["content_sha256"] == h.db.one("SELECT content_sha256 FROM profile_version WHERE version_id=1")[0]
    )
    # a stale undo button (no longer the current version) does nothing
    await h.gw.handle_update(callback(h, undo))
    assert s.current("owner")["version_id"] == 3


def test_reject_is_remembered_and_a_stale_proposal_is_superseded(tmp_path):
    h = seeded(tmp_path)
    s = store(h)
    pid, _ = s.propose(
        "owner",
        "add",
        "do",
        "Lists of three items are fine.",
        source="sent_mail",
        support=3,
        created_by="job:1",
    )
    h_ = s.proposal(pid)["payload_sha256"][:12]
    assert s.decide(pid, False, AUTH, AUTH, "private", h_).ok
    # the same learned change is not proposed again for half a year
    assert s.propose(
        "owner", "add", "do", "Lists of three items are fine.", source="sent_mail", created_by="job:2"
    ) == (None, "rejected before")
    # a removal whose line was removed meanwhile: superseded, nothing applied
    a, _ = s.propose("owner", "remove", "dont", "", "No emojis", source="chat", created_by="shelly")
    b, _ = s.propose(
        "owner",
        "replace",
        "dont",
        "Emojis only with family.",
        "No emojis",
        source="chat",
        created_by="shelly",
    )
    assert s.decide(a, True, AUTH, AUTH, "private", s.proposal(a)["payload_sha256"][:12]).ok
    d = s.decide(b, True, AUTH, AUTH, "private", s.proposal(b)["payload_sha256"][:12])
    assert not d.ok and s.proposal(b)["status"] == "superseded"
    # a secret can never be proposed
    with pytest.raises(PF.ProfileError):
        s.propose(
            "owner", "add", "do", "Use password Hunter22 for the bank", source="chat", created_by="shelly"
        )


# ---- the Sent reader --------------------------------------------------------------------------------


def _box(st: Store, acc: str, name: str) -> None:
    url = f"imap://{acc}/" + urllib.parse.quote(name, safe="/")
    st.boxes[(acc, name)] = st._exec("INSERT INTO mailboxes (url) VALUES (?)", url)


def _emlx(
    st: Store,
    acc: str,
    box: str,
    rowid: int,
    *,
    frm: str,
    to: list[str],
    subject: str,
    body: str,
    html: bool = False,
) -> None:
    mbox = st.vdir / acc
    for part in box.split("/"):
        mbox = mbox / f"{part}.mbox"
    n = rowid // 1000
    data = mbox / "5E6F7A8B-STORE" / "Data"
    msgs = data.joinpath(*reversed(str(n)), "Messages") if n else data / "Messages"
    msgs.mkdir(parents=True, exist_ok=True)
    ctype = "text/html" if html else "text/plain"
    raw = (
        f"Message-ID: <{rowid}@x>\r\nSubject: {subject}\r\nFrom: Me <{frm}>\r\nTo: {', '.join(to)}\r\n"
        f"Content-Type: {ctype}; charset=utf-8\r\n\r\n{body}\r\n"
    ).encode()
    plist = b'<?xml version="1.0"?><plist version="1.0"><dict></dict></plist>'
    (msgs / f"{rowid}.emlx").write_bytes(str(len(raw)).encode() + b"\n" + raw + plist)


def sent(
    st: Store,
    acc: str,
    box: str,
    *,
    frm=ME,
    to=("ana@example.com",),
    subject="Re: plan",
    body="Thanks Ana, works for me.\n\nOwner",
    received=NOW - DAY,
    labels=(),
    html=False,
) -> int:
    rid = st.add(
        acc,
        box,
        f"<s{received}{subject}@x>",
        received=received,
        subject=subject,
        emlx=None,
        sender=frm,
        labels=labels,
    )
    _emlx(st, acc, box, rid, frm=frm, to=list(to), subject=subject, body=body, html=html)
    return rid


@pytest.fixture
def mail(tmp_path):
    st = Store(tmp_path / "Mail")
    _box(st, ACC, "[Gmail]/Sent Mail")
    _box(st, ICL, "INBOX")
    _box(st, ICL, "Sent Messages")
    _box(st, OTHER, "Sent Messages")
    return st


def test_sent_reader_gmail_labels_icloud_owner_filter_and_stripping(mail):
    quoted = (
        "Sounds good, see you Thursday.\n\nOwner\n\nOn Mon, Oct 26, 2026 at 9:00 AM Ana Perez "
        "<ana@example.com>\nwrote:\n> Can we meet Thursday?\n> Secret project details here"
    )
    g = sent(mail, ACC, "[Gmail]/All Mail", body=quoted, labels=("[Gmail]/Sent Mail",))
    i = sent(
        mail,
        ICL,
        "Sent Messages",
        frm=ME_WORK,
        to=["luis@work.example"],
        subject="Avance",
        body="Hola Luis,\n\nTe paso el avance del proyecto para que lo revises.\n\nSaludos,\nOwner\n"
        "-- \nSam Rivera | Director | +1 555 0100",
        received=NOW - 2 * DAY,
    )
    # in Sent but not from him (a delegate / a Sent copy of someone else's mail): skipped
    sent(mail, ICL, "Sent Messages", frm="assistant@example.com", body="Sent on his behalf.")
    # from him but not in Sent (a message to himself in the inbox): not read
    sent(mail, ACC, "INBOX", body="Note to self in the inbox.")
    # Gmail INBOX label only: not Sent
    sent(mail, ACC, "[Gmail]/All Mail", body="Inbox copy only.", labels=("INBOX",))
    # a non-allowlisted account's Sent: never read
    sent(mail, OTHER, "Sent Messages", body="Work account not on the allowlist.")
    # older than `since`: not read; a forward without his words: skipped
    sent(mail, ICL, "Sent Messages", frm=ME_WORK, body="Old one.", received=NOW - 400 * DAY)
    sent(
        mail,
        ICL,
        "Sent Messages",
        frm=ME_WORK,
        subject="Fwd: invoice",
        body="---------- Forwarded message ---------\nFrom: x\nInvoice attached.",
    )
    r = MS.scan_sent([ACC, ICL], NOW - 365 * DAY, owner_addresses=[ME, ME_WORK], mail_root=mail.root)
    assert r.sent_boxes == 2 and r.candidates == 3 and r.skipped == 1  # g, i and the forward
    by_row = {m.rowid: m for m in r.messages}
    assert set(by_row) == {g, i}
    assert by_row[g].body == "Sounds good, see you Thursday.\n\nOwner"  # quote cut
    assert "Secret project" not in by_row[g].body and by_row[g].lang == "en"
    es = by_row[i]
    assert es.lang == "es" and es.audience == "work" and "+1 555" not in es.body  # signature cut
    assert es.body.endswith("Saludos,\nOwner")
    # no recipient address leaves the child
    dumped = json.dumps([m.__dict__ for m in r.messages])
    assert "ana@example.com" not in dumped and "luis@work.example" not in dumped
    assert r.newest == NOW - DAY
    # the cursor: only newer mail on the next run
    assert (
        MS.scan_sent([ACC, ICL], NOW - DAY, owner_addresses=[ME, ME_WORK], mail_root=mail.root).messages == []
    )
    # fail closed: no owners, no accounts
    with pytest.raises(MS.MailStoreConfigError):
        MS.scan_sent([ACC], None, owner_addresses=[], mail_root=mail.root)
    with pytest.raises(MS.MailStoreConfigError):
        MS.scan_sent([], None, owner_addresses=[ME], mail_root=mail.root)


def test_sent_sample_is_capped_per_recipient_and_mixes_languages(mail):
    for k in range(12):
        sent(
            mail,
            ICL,
            "Sent Messages",
            to=["boss@example.com"],
            subject=f"Update {k}",
            body="Thanks, I will send the report today and let you know.",
            received=NOW - k * 3600,
        )
    for k in range(3):
        sent(
            mail,
            ICL,
            "Sent Messages",
            to=[f"amigo{k}@example.com"],
            subject=f"Hola {k}",
            body="Hola, gracias por todo, nos vemos el sábado para la comida.",
            received=NOW - 50000 - k,
        )
    r = MS.scan_sent([ICL], None, owner_addresses=[ME], mail_root=mail.root, limit=10, per_recipient=4)
    langs = [m.lang for m in r.messages]
    assert len(r.messages) <= 10 and langs.count("es") == 3 and langs.count("en") == 4


def test_strip_quoted_variants():
    assert MS.strip_quoted("Ok.\n\nEl lun, 26 oct 2026 a las 9:00, Ana <a@x> escribió:\n> hola") == "Ok."
    assert MS.strip_quoted("Done.\n\nFrom: Ana\nSent: Monday\nSubject: x") == "Done."
    assert MS.strip_quoted("Yes\n> quoted line\nThanks") == "Yes\nThanks"
    assert MS.strip_quoted("Fine.\n\nSent from my iPhone") == "Fine."
    assert (
        MS.strip_quoted("On Monday we ship the release.\nThanks") == "On Monday we ship the release.\nThanks"
    )


# ---- the restricted learning session -----------------------------------------------------------------


def test_style_session_is_restricted_and_its_output_checked(tmp_path):
    cl = Claude(tmp_path / "claude")
    cl.answer({"observations": []})
    body = "Hola Luis, te paso el avance del proyecto para que lo revises con calma mañana."
    prompt = ST.build_prompt([ST.Email("es", "work", 1, 0, "Avance", body)], "Sign-offs: x", [])
    ans, data = EP.run_restricted(
        prompt,
        claude_bin=str(cl.path),
        work_root=tmp_path / "w",
        model="sonnet",
        timeout_s=30,
    )
    rec = cl.log()
    argv = rec["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--dangerously-skip-permissions" not in argv
    assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert json.loads(argv[argv.index("--json-schema") + 1]) == ST.STYLE_SCHEMA
    assert body not in " ".join(argv) and body in rec["stdin"]  # the emails go on stdin only
    assert T.FENCE_BEGIN in rec["stdin"] and rec["cwd_files"] == []
    assert not any(k.startswith("HARBOR_") for k in rec["env"])
    assert ans == {"observations": []}
    # the output check: copies, addresses, identity, bad shapes
    good = {
        "section": "voice_es",
        "op": "add",
        "text": 'Spanish work emails open with "Hola <first name>,"',
        "reason": "Most Spanish work emails",
        "support": 5,
        "basis": "emails",
    }
    copy = dict(good, text="te paso el avance del proyecto para que lo revises con calma")
    addr = dict(good, text="Writes to luis@work.example about projects")
    ident = dict(good, section="identity", text="Works on project X")
    obs, dropped = ST.parse_output({"observations": [good, copy, addr, ident]}, [body])
    assert obs == [dict(good, old_text="")] and dropped == 3
    with pytest.raises(ST.StyleError):
        ST.parse_output({"observations": [], "run": "rm -rf /"}, [body])
    with pytest.raises(ST.StyleError):
        ST.parse_output("not json", [body])
    # merge: support adds up across batches; below the minimum only a correction keeps it
    weak = dict(good, text="Uses short paragraphs.", support=1)
    corr = dict(good, text="Never says jumping on this.", support=0, basis="correction")
    merged = ST.merge([[good, weak], [dict(good, support=2), corr]])
    assert [m["text"] for m in merged] == [corr["text"], good["text"]] and merged[1]["support"] == 7


# ---- the learning job end to end ----------------------------------------------------------------------


def _allowlist(tmp_path: Path) -> Path:
    p = tmp_path / "mail-allowlist.json"
    p.write_text(json.dumps({"enabled": True, "accounts": [ACC, ICL], "owner_addresses": [ME, ME_WORK]}))
    return p


async def test_learning_job_end_to_end_proposes_only_and_counts_budget(tmp_path, mail):
    h = seeded(tmp_path)
    await h.start()
    jid, msg = profile_admin.create_job(h.db)
    assert "created job" in msg and profile_admin.create_job(h.db)[0] == jid  # idempotent
    s = store(h)
    s.correction(
        "owner",
        "chat",
        "I would never write 'per my last email'",
        "Per my last email, ...",
        created_by="shelly",
    )
    maint = tmp_path / "maint"
    maint.mkdir()
    eng = Engine(EngineStore(h.db), maint, handlers={"run": h.service.web.run_handler})
    assert "fires at the next" in profile_admin.run_now(h.db)
    assert eng.tick()["fired"] == 1
    c = h.client(MINI_TOKEN)
    c.post(
        "/v1/register",
        json={
            "protocol_version": 1,
            "hostname": "h",
            "claude_version": "2.1.311",
            "capabilities": {W.ENGINE_CAPABILITY: True},
        },
    )
    lease = c.post("/v1/lease/next").json()["task"]
    e = lease["engine"]
    assert e["mode"] == "style" and e["since"] is None and e["limit"] == 400 and e["backfill_days"] == 365
    assert e["corrections"][0]["note"].startswith("I would never") and "Sign-offs" in e["profile"]
    assert "Identity" not in e["profile"] and e["budget"]["model_ok"] is True
    assert "profile" not in lease  # an engine step never gets the chat profile block
    # the worker: Sent mail from the fixture store, a fake restricted session
    secret_body = "Hola Luis, te paso el avance confidencial del proyecto Albatros para revisarlo."
    sent(
        mail,
        ICL,
        "Sent Messages",
        frm=ME_WORK,
        to=["luis@work.example"],
        subject="Avance",
        body=secret_body,
        received=int(datetime.now().timestamp()) - DAY,
    )
    cl = Claude(tmp_path / "claude")
    cl.answer(
        {
            "observations": [
                {
                    "section": "voice_es",
                    "op": "add",
                    "text": 'Spanish work emails open with "Hola <first name>,"',
                    "reason": "Seen in Spanish work emails",
                    "support": 4,
                    "basis": "emails",
                },
                {
                    "section": "dont",
                    "op": "add",
                    "text": 'Never write "per my last email".',
                    "reason": "His correction",
                    "support": 0,
                    "basis": "correction",
                },
                {
                    "section": "identity",
                    "op": "add",
                    "text": "Works on project Albatros",
                    "reason": "x",
                    "support": 9,
                    "basis": "emails",
                },
            ]
        }
    )
    settings = W.EngineSettings(
        state_dir=tmp_path / "state", allowlist=_allowlist(tmp_path), mail_root=mail.root, memory_gate=False
    )
    res = EP.run_style(SimpleNamespace(claude_bin=str(cl.path)), e, settings, lambda: True)
    rep = json.loads(res.result)["engine"]
    assert res.ok and rep["analysed"] == 1 and rep["sessions"] == 1 and rep["corrections_used"] == [1]
    assert secret_body not in res.result and "luis@" not in res.result  # no copies in the report
    assert secret_body in cl.log()["stdin"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": res.result},
    )
    assert r.status_code == 200, r.text
    # proposals only: the profile is still version 1; identity was never learnable
    assert s.current("owner")["version_id"] == 1
    pend = s.pending("owner")
    assert sorted(p["source"] for p in pend) == ["correction", "sent_mail"]
    assert h.db.one("SELECT COUNT(*) FROM profile_correction WHERE used_at IS NULL")[0] == 0
    assert h.db.one("SELECT kind, cost_usd FROM engine_usage")[:] == ("profile_learn", 0.01)
    st = h.db.one("SELECT * FROM profile_learn_state")
    assert st["analysed"] == 1 and st["last_sent_at"] > 0
    assert h.db.one("SELECT state FROM job_run")[0] == "ok"
    # nothing of the email body is stored anywhere in agent.sqlite
    con = sqlite3.connect(h.cfg.db_path)
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in con.execute(f"SELECT * FROM {t}"):
            assert "Albatros" not in json.dumps(row, default=str), t
    con.close()
    # the next run reads only newer mail, at the weekly cap
    # the backfill used this week's slot; the next Sunday's run fires on time
    nxt = h.db.one("SELECT next_run_at FROM job WHERE job_id=?", (jid,))[0]
    h.clock.t = datetime.fromisoformat(nxt.replace("Z", "+00:00")) + timedelta(seconds=30)
    assert eng.tick()["fired"] == 1
    c.post(
        "/v1/register",
        json={
            "protocol_version": 1,
            "hostname": "h",
            "claude_version": "2.1.311",
            "capabilities": {W.ENGINE_CAPABILITY: True},
        },
    )
    e2 = c.post("/v1/lease/next").json()["task"]["engine"]
    assert e2["mode"] == "style" and e2["since"] == st["last_sent_at"] and e2["limit"] == 150


def test_learning_run_reads_every_batch_with_no_session_or_budget_cap(tmp_path, mail):
    for k in range(60):
        sent(
            mail,
            ICL,
            "Sent Messages",
            to=[f"p{k}@example.com"],
            subject=f"S{k}",
            body=f"Thanks for the update number {k}, I will review it today.",
            received=NOW - k * 60,
        )
    cl = Claude(tmp_path / "claude")
    cl.answer({"observations": []})
    settings = W.EngineSettings(
        state_dir=tmp_path / "state", allowlist=_allowlist(tmp_path), mail_root=mail.root, memory_gate=False
    )
    base = {
        "mode": "style",
        "job_id": 1,
        "run_id": 1,
        "person": "owner",
        "since": NOW - 30 * DAY,
        "limit": 400,
        "max_sessions": 2,  # an old lease field: ignored since task 0143b
        "session_usd": 0.4,
        "run_usd": 0.5,
        "corrections": [],
        "budget": {"model_ok": False, "why": "60 model runs today"},  # informational only now
    }
    cfg = SimpleNamespace(claude_bin=str(cl.path))
    rep = json.loads(EP.run_style(cfg, base, settings, lambda: True).result)["engine"]
    # 60 emails in batches of 25: three sessions, every email read, nothing cut
    assert rep["sessions"] == 3 and rep["analysed"] == 60 and rep["cut"] is False


# ---- corrections: the email card and chat --------------------------------------------------------------


async def test_email_card_change_reply_and_reject_become_corrections(tmp_path):
    h = seeded(tmp_path)
    tid, c, thread = await parked_task(h, ask_body())
    out = h.db.one("SELECT telegram_message_id, reply_markup, text FROM outbound_message WHERE kind='ask'")
    assert "reply to this message with what you would change" in out["text"]
    change = btn(out["reply_markup"], "Change")
    await h.gw.handle_update(callback(h, change))
    assert the_ask(h)["status"] == "pending"  # [Change] only says how; nothing decided
    answered = [d for e, d in h.bot.calls if e == "answerCallbackQuery"]
    assert "Reply to the email card" in answered[-1]["text"]
    await h.gw.handle_update(
        message(
            h, "Too formal. Just say: sábado a las 8, nos vemos.", thread, reply_to=out["telegram_message_id"]
        )
    )
    a = the_ask(h)
    assert a["status"] == "answered" and a["answer_choice"] == "reject"
    assert a["answer"].startswith("change: Too formal")
    assert (
        h.db.one("SELECT decision FROM harbor_mac_approval WHERE approval_id=?", (f"ask-{a['ask_id']}",))[0]
        == "rejected"
    )  # nothing can be sent
    corr = h.db.one("SELECT * FROM profile_correction")
    assert corr["kind"] == "mail_change" and corr["note"].startswith("Too formal")
    assert "nos vemos el sábado" in corr["draft_excerpt"] and corr["ask_id"] == a["ask_id"]
    # the resumed session gets the change to redraft
    lease = c.post("/v1/lease/next").json()["task"]
    assert "He did NOT approve this email" in lease["prompt"] and "Too formal" in lease["prompt"]
    assert "Owner's profile" in lease["profile"]


async def test_email_card_reject_is_a_correction_without_words(tmp_path):
    h = seeded(tmp_path)
    await parked_task(h, ask_body())
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Reject")))
    corr = h.db.one("SELECT * FROM profile_correction")
    assert corr["kind"] == "mail_reject" and corr["note"] == "" and corr["draft_excerpt"]


async def test_engine_tool_proposes_and_records_but_never_applies(tmp_path):
    h = seeded(tmp_path)
    topics = await h.start()
    cid = h.db.conversation_for(AUTH, topics["mac_mini"], "mac_mini", "Mac mini", "mini-worker")[
        "conversation_id"
    ]
    d = h.service.engine_desk
    ctx = act.CallContext("shelly", "personal:owner", "owner", "shelly", "chat", None, cid)
    shown = d.call(ctx, "profile_show", {})
    assert shown.status == "ok" and "Sign-offs" in shown.text
    r = d.call(
        ctx,
        "profile_propose",
        {
            "change": "remove",
            "section": "dont",
            "old_text": "No emojis",
            "reason": "He said emojis are fine with family",
        },
    )
    assert r.status == "ok" and "one tap" in r.text
    assert store(h).current("owner")["version_id"] == 1  # proposed, not applied
    card = h.db.one("SELECT * FROM outbound_message WHERE kind='profile:card'")
    assert card["conversation_id"] == cid and "Remove" in card["text"]
    bad = d.call(ctx, "profile_propose", {"change": "add", "section": "do", "text": "Bank PIN codes go here"})
    assert bad.status == "refused"
    bad = d.call(
        ctx, "profile_propose", {"change": "add", "section": "do", "text": "ok line", "approved": True}
    )
    assert bad.status == "refused"  # no extra fields: approval is never an argument
    r = d.call(
        ctx,
        "profile_correction",
        {"note": "I wouldn't say it like that: too stiff", "draft_excerpt": "Dear Sir or Madam"},
    )
    assert r.status == "ok"
    assert h.db.one("SELECT kind, note FROM profile_correction")[:] == (
        "chat",
        "I wouldn't say it like that: too stiff",
    )


# ---- /profile and the weekly review ------------------------------------------------------------------


async def test_profile_command(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile"))
    last = h.db.query("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")[0]["text"]
    assert "Your profile (version 1)" in last and "Sign-offs:" in last
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile forget No em dashes."))
    card = h.db.one("SELECT * FROM outbound_message WHERE kind='profile:card'")
    assert "No em dashes." in card["text"] and "Remove" in card["text"]
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile add chat Replies are often one line."))
    assert h.db.one("SELECT COUNT(*) FROM profile_proposal WHERE status='pending'")[0] == 2
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile add do my password is x1"))
    assert "Not done" in h.db.query("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")[0]["text"]
    await h.gw.handle_update(callback(h, btn(card["reply_markup"], "Approve")))
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile history"))
    hist = h.db.query("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")[0]["text"]
    assert "v2" in hist and "remove" in hist and "first version" in hist
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile undo"))
    assert store(h).current("owner")["source"] == "undo"
    await h.gw.handle_update(msg_update(h.bot, h.next_uid(), "/profile learn"))
    assert (
        "No learning job yet"
        in h.db.query("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")[0]["text"]
    )


async def test_weekly_review_posts_each_pending_profile_change_as_a_card(tmp_path, monkeypatch):
    monkeypatch.setattr(RC.RulesDesk, "tz", property(lambda self: "UTC"))
    h = seeded(tmp_path)
    await h.start()
    store(h).propose(
        "owner",
        "add",
        "chat",
        "Replies are often one line.",
        source="sent_mail",
        support=5,
        created_by="job:1",
    )
    assert RV.pending_profile_changes(h.db, "personal:owner") == 1
    h.clock.t = datetime(2026, 10, 25, 18, 5, tzinfo=UTC)
    assert await h.gw.rules.weekly() is True
    review = h.db.one("SELECT text, message_thread_id FROM outbound_message WHERE kind='rules:review'")
    assert "Profile: 1 proposed change" in review["text"]
    card = h.db.one("SELECT * FROM outbound_message WHERE kind='profile:card'")
    assert card["message_thread_id"] == review["message_thread_id"] and "Approve" in card["reply_markup"]


# ---- loaded into sessions and triage ------------------------------------------------------------------


async def test_profile_is_in_chat_session_instructions_and_in_triage_drafts(tmp_path):
    h = seeded(tmp_path)
    topics = await h.start()
    await h.send("draft a reply to Ana", thread_id=topics["mac_mini"])
    lease = h.register(MINI_TOKEN).post("/v1/lease/next").json()["task"]
    assert lease["profile"].startswith("Owner's profile (version 1)")
    brief = runner_claude.system_brief(lease, "Mac mini Agent")
    assert 'English emails: sign "Sam Rivera."' in brief and "profile_correction" in brief
    assert "Owner's profile" not in runner_claude.system_brief(dict(lease, kind="dev"), "x")
    huge = dict(lease, profile="x" * 50_000)
    assert len(runner_claude.system_brief(huge, "x")) < 4000 + 2000  # the worker's own cap
    # no profile row for the chat (another user): no block
    with h.db.tx() as c:
        assert PF.lease_text(c, STRANGER) is None
    # triage: the writing part goes into the prompt, outside the untrusted fence
    with h.db.tx() as c:
        w = PF.writing_text(c, "owner")
    item = T.TriageItem("m1", "<a@x>", "INBOX", "Ana", "ana@example.com", "Hi", "2026-10-25", [], "Body")
    p = T.build_prompt([item], "2026-10-25", "UTC", [], w)
    assert p.index("How Owner writes") < p.index(T.FENCE_BEGIN) and 'sign "Sam Rivera."' in p
    assert "How Owner writes" not in T.build_prompt([item], "2026-10-25", "UTC", [])


def test_corrected_drafts_are_blanked_after_90_days_release_2_review(tmp_path):
    h = seeded(tmp_path)
    s = store(h)
    old = s.correction("owner", "chat", "too formal", "Dear Ana, ...", created_by="shelly")
    h.clock.advance(80 * 86400)
    new = s.correction("owner", "chat", "shorter", "Hola Ana ...", created_by="shelly")
    h.clock.advance(11 * 86400)  # the first is now 91 days old, the second 11
    assert PF.purge_draft_excerpts(h.db) == 1
    rows = {r["correction_id"]: r for r in h.db.query("SELECT * FROM profile_correction")}
    assert rows[old]["draft_excerpt"] == "" and rows[old]["note"] == "too formal"  # his words stay
    assert rows[new]["draft_excerpt"] == "Hola Ana ..."
    assert PF.purge_draft_excerpts(h.db) == 0
    # the coordinator runs it from maintenance, at most hourly, and never fails on it
    h.service._drafts_purged_at = -1e9
    h.clock.advance(80 * 86400)
    h.service.maintenance()
    assert h.db.one("SELECT draft_excerpt FROM profile_correction WHERE correction_id=?", (new,))[0] == ""
