"""Task 0073 + release 2 review (B1, S3): formatted (HTML) email from a chat session.

The Markdown converter lives twice: agent_harbor/mail_html.py (approval-time checks, preview) and
harbor-mac's Sources/mailhtml.swift (what is actually sent). Both must give byte-identical output,
so a corpus and a fixed-seed fuzz set run through both. Sending is the helper's alone (the SMTP
credential is a Keychain item only the helper can read); the helper tests use a testing build whose
SMTP step writes the message to a file instead of running curl. No network, no Keychain."""

from __future__ import annotations

import io
import json
import random
import shutil
import subprocess
import sys
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path

import pytest
from test_ask_tool import _mcp, btn, callback, parked_task, the_ask
from test_chat_mail_send import RULES_FILE, now_harness, view

from agent_harbor import ask, mail_html, send_reconcile
from agent_harbor.worker import ask_park, risky_hook

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools" / "harbor-mac" / "build.sh"
HARBOR_MAIL = ROOT / "tools" / "mail" / "bin" / "harbor-mail"

BODY = (
    "# Lista de la semana\n\n"
    "Hola Ana, esto es **importante** y *urgente*.\n"
    "Segunda línea del mismo párrafo.\n\n"
    "- leche\n- pan con [receta](https://example.com/pan?a=1&b=2)\n\n"
    "1. primero\n2. segundo\n\n"
    "| Producto | Cantidad |\n|---|---:|\n| Leche | 2 |\n| Pan | 1 |\n\n"
    "> nota citada\n\n"
    "<script>alert(1)</script> y [malo](javascript:alert(1)) y snake_case_name\n"
)
MAIL = {
    "to": ["ana@example.com"],
    "cc": ["luis@example.com"],
    "bcc": ["yo@example.com"],
    "subject": "Lista de la semana",
    "body": BODY,
    "format": "html",
}
CANON = {**MAIL, "from": "Sam Rivera <owner@icloud.example>"}  # task 0072 display name (release 2)


# ---- conversion ------------------------------------------------------------------------------------------


def test_markdown_to_html_is_deterministic_and_escapes_raw_html():
    h = mail_html.to_html(BODY)
    assert h == mail_html.to_html(BODY)
    assert "<h1>Lista de la semana</h1>" in h
    assert "<strong>importante</strong>" in h and "<em>urgente</em>" in h
    assert "esto es <strong>importante</strong> y <em>urgente</em>.<br>Segunda línea" in h
    assert (
        '<ul><li>leche</li><li>pan con <a href="https://example.com/pan?a=1&amp;b=2">receta</a></li></ul>'
        in h
    )
    assert '<ol><li value="1">primero</li><li value="2">segundo</li></ol>' in h
    assert "<table" in h and ">Producto</th>" in h and ">Leche</td>" in h and ">2</td>" in h
    assert "<blockquote" in h and "nota citada" in h
    assert "<script>" not in h and "&lt;script&gt;" in h
    assert 'href="javascript' not in h and "[malo](javascript:alert(1))" in h
    assert "snake_case_name" in h and "<em>case</em>" not in h


def test_plain_text_alternative_has_no_markers_and_shows_urls():
    t = mail_html.to_text(BODY)
    assert "**" not in t and "# Lista" not in t and "Lista de la semana" in t
    assert "receta (https://example.com/pan?a=1&b=2)" in t
    assert "|---" not in t and "| Leche | 2 |" in t


def test_review_s3_lists_keep_their_numbers_and_years_are_not_lists():
    h = mail_html.to_html("3. tres\n4. cuatro\n\n2026. fue un buen año\n\n1000. mil")
    assert '<ol><li value="3">tres</li><li value="4">cuatro</li></ol>' in h
    assert "<p>2026. fue un buen año</p>" in h and "<p>1000. mil</p>" in h


def test_review_s3_backslash_escapes():
    h = mail_html.to_html("\\*no\\* *sí* \\[x\\](https://e.com) a\\_b\\_c")
    assert "*no*" in h and "<em>sí</em>" in h and "<a " not in h and "[x](https://e.com)" in h
    assert "a_b_c" in h
    assert mail_html.to_text("\\*no\\* *sí*").strip() == "*no* sí"
    # an escaped pipe stays inside its cell
    h = mail_html.to_html("| a | b |\n|---|---|\n| x \\| y | z |")
    assert ">x | y</td>" in h and ">z</td>" in h
    # a code span keeps its backslashes and is never emphasized
    assert "<code" in mail_html.to_html("`a\\*b*`") and "a\\*b*</code>" in mail_html.to_html("`a\\*b*`")


def test_review_s3_wider_table_row_is_refused():
    with pytest.raises(mail_html.MarkdownError, match="3 cells but the header has 2"):
        mail_html.to_html("| a | b |\n|---|---|\n| 1 | 2 | secreto |")
    assert mail_html.to_html("| a | b |\n|---|---|\n| 1 |").count("<td") == 2  # shorter rows are padded


@pytest.mark.parametrize(
    "md",
    [
        "[paypal.com](https://evil.example/login)",
        "[www.bank.mx](https://bank.mx.evil.io)",
        "[https://paypal.com](https://paypal.com@evil.example/)",
        "[Entra a paypal.com/login ya](https://evil.example)",
        "[ana@example.com](mailto:otra@evil.example)",
        "[ana@example.com](https://example.com)",
        "[factura.zip](https://evil.example/x)",
    ],
)
def test_review_s3_link_text_that_names_another_site_is_refused(md):
    with pytest.raises(mail_html.MarkdownError, match="looks like"):
        mail_html.to_html(md)


@pytest.mark.parametrize(
    "md",
    [
        "[la receta](https://evil.example)",
        "[example.com](https://docs.example.com/a)",
        "[www.example.com](https://example.com)",
        "[report.pdf](https://drive.google.com/x)",
        "[ana@example.com](mailto:Ana@Example.com?subject=hola)",
        "[e.g. esto](https://x.example)",
        "[v3.5 notes](https://x.example)",
    ],
)
def test_review_s3_honest_link_text_is_fine(md):
    assert "<a href=" in mail_html.to_html(md)


# ---- policy, hash, MCP ----------------------------------------------------------------------------------


def test_check_mail_html_defaults_to_icloud_and_refuses_gmail_from():
    m, why = ask.check_mail(MAIL)
    assert why is None and m == CANON
    assert ask.check_mail(CANON)[0] == CANON  # the named From is idempotent (0072 + 0073, release 2)
    m, why = ask.check_mail({**MAIL, "from": "owner@example.com"})
    assert m is None and "iCloud" in why and "plain text" in why
    m, why = ask.check_mail({**MAIL, "format": "pdf"})
    assert m is None and "format" in why
    # plain text stays exactly as before (six keys, same hash as harbor-mac computes)
    plain, _ = ask.check_mail({**MAIL, "format": "text"})
    assert "format" not in plain and plain["from"] == f"Sam Rivera <{ask.DEFAULT_FROM}>"
    assert ask.mail_action(plain) == "mail.send" and ask.mail_action(CANON) == "mail.send_html"
    # the hash covers the format: same text as plain is another hash
    assert ask.mail_hash(CANON) != ask.mail_hash({**CANON, "format": None})
    assert ask.mail_hash(CANON) != ask.mail_hash({**CANON, "body": BODY + "x"})


@pytest.mark.parametrize(
    "body,why",
    [
        ("| a | b |\n|---|---|\n| 1 | 2 | 3 |", "header has 2"),
        ("[paypal.com](https://evil.example)", "looks like a web address"),
        ("hola\x0bmundo", "control characters"),
        ("hola\u2028mundo", "control characters"),
        ("hola\x85mundo", "control characters"),
    ],
)
def test_check_mail_refuses_bodies_the_helper_would_render_differently(body, why):
    m, reason = ask.check_mail({**MAIL, "body": body})
    assert m is None and why in reason
    # plain text keeps its old rules (these checks are for the formatted path only)
    assert ask.check_mail({**MAIL, "body": body, "format": "text"})[0] is not None


@pytest.mark.parametrize("ch", ["\xad", "\u180e", "\u2060", "\u2062", "\u2064", "\U000e0041", "\U000e007f"])
def test_more_invisible_characters_are_refused(ch):
    m, why = ask.check_mail({**MAIL, "format": "text", "body": f"hola{ch}mundo"})
    assert m is None and "invisible" in why
    m, why = ask.check_mail({**MAIL, "format": "text", "subject": f"a{ch}b"})
    assert m is None and "invisible" in why


def test_mcp_server_relays_the_format(tmp_path):
    import os

    f = tmp_path / "ask-1.json"
    out = _mcp({**os.environ, "HARBOR_ASK_FILE": str(f)}, [{"question": "Send the list?", "mail": MAIL}])
    tool = out[1]["result"]["tools"][0]
    assert "format" in tool["inputSchema"]["properties"]["mail"]["properties"]
    assert "send-html" in tool["description"] and "by default" in tool["description"]
    assert not out[2]["result"]["isError"]
    body = json.loads(f.read_text())
    assert body["mail"] == CANON and body["action"]["tool"] == "mail.send_html"
    assert ask_park.sanitize(body)["mail"] == CANON


# ---- Python never sends (review B1) ----------------------------------------------------------------------


def _py(*argv: str, mail: dict | None = None) -> tuple[int, dict]:
    import contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mail_html.main(list(argv), stdin=io.StringIO(json.dumps(mail or CANON, ensure_ascii=False)))
    return code, json.loads(buf.getvalue())


def test_python_has_no_send_path_and_reads_no_credential():
    for cmd in ("send", "check-smtp"):
        code, out = _py(cmd, "--approval", "ask-1", "--input", "-")
        assert code == 2 and out["error"] == "usage"
    src = (ROOT / "src" / "agent_harbor" / "mail_html.py").read_text()
    for gone in (
        "example-1password-service-account",
        "find-generic-password",
        "smtplib",
        "OP_SERVICE_ACCOUNT",
    ):
        assert gone not in src, gone
    for name in ("credentials", "smtp_send", "check_approval", "consume_approval", "app_root"):
        assert not hasattr(mail_html, name), name
    code, out = _py("hash", "--input", "-")
    assert code == 0 and out["payload_hash"] == ask.mail_hash(CANON)
    code, out = _py("preview", "--input", "-")
    assert (
        code == 0 and out["html"] == mail_html.to_html(BODY) and out["bcc_trace"] == "owner@icloud.example"
    )


# ---- the helper: same rendering, the approved message only, once -------------------------------------------

needs_swift = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None, reason="needs macOS and swiftc"
)


@pytest.fixture(scope="module")
def helper(tmp_path_factory) -> Path:
    if sys.platform != "darwin" or shutil.which("swiftc") is None:
        pytest.skip("needs macOS and swiftc")
    dest = tmp_path_factory.mktemp("hm") / "harbor-mac-testing"
    p = subprocess.run(
        ["/bin/zsh", str(BUILD), "--testing", "--out", str(dest)], capture_output=True, text=True, timeout=600
    )
    assert p.returncode == 0, p.stderr + p.stdout
    return dest


def hm(binary: Path, root: Path, *args: str, stdin: str = "", stop: str = "", env: dict | None = None):
    e = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root.parent),
        "HARBOR_MAC_ROOT": str(root),
        "HARBOR_MAC_SKIP_DISCLAIM": "1",
        "HARBOR_MAC_STOP_BEFORE_FRAMEWORK": stop,
        **(env or {}),
    }
    p = subprocess.run([str(binary), *args], input=stdin, capture_output=True, text=True, env=e, timeout=60)
    lines = p.stdout.strip().splitlines()
    assert len(lines) == 1, (p.stdout, p.stderr)
    return p.returncode, json.loads(lines[0])


def render_swift(binary: Path, root: Path, body: str):
    code, out = hm(binary, root, "mail", "render-html", "--input", "-", stdin=json.dumps({"body": body}))
    return code, out


def render_py(body: str):
    try:
        return 0, {"html": mail_html.to_html(body), "text": mail_html.to_text(body)}
    except mail_html.MarkdownError:
        return 4, None


CORPUS = [
    BODY,
    "3. tres\n4. cuatro\n\n2026. fue un buen año",
    "\\*no\\* *sí* \\[x\\](https://e.com) a\\_b\\_c `a\\*b*`",
    "| a | b |\n|---|---|\n| x \\| y | z |\n| solo |",
    "| a | b |\n|---|---|\n| 1 | 2 | 3 |",
    "[paypal.com](https://evil.example/login) y [ok](https://ok.example)",
    "[example.com](https://docs.example.com/a) [ana@example.com](mailto:ana@example.com)",
    "- uno\n  sigue\n- dos\n\t* tres\n\n---\n\n> cita *uno*\n> dos",
    "## Título ##\n### C#\n####### no",
    "**negrita _y cursiva_** __otra__ *a*b* 2*3*4 snake_case_x _x_",
    "emoji 😀 **😀** é [é](https://é.example) `<b>`",
    "línea con espacios finales   \n\n\n\nfin",
    "[`code` en link](https://x.example) [**b**](mailto:a@b.co)",
    "\r\nwindows\r\nlines\rold mac",
]


@needs_swift
def test_helper_renders_exactly_like_python_corpus_and_fuzz(helper, tmp_path):
    root = tmp_path / "agent-harbor"
    alpha = list("ab *_`#|-:>[]()\\.1234\n\n  \t!@/") + [
        "https://x.com",
        "paypal.com",
        "é",
        "ü",
        "😀",
        "é",
        "mailto:a@b.co",
        "**",
        "1. ",
        "- ",
        "| a | b |\n|---|---|\n",
        "\\|",
        "www.",
        "@",
        "2026. ",
        "[a.com](https://b.com)",
    ]
    rnd = random.Random(20261028)
    bodies = list(CORPUS)
    while len(bodies) < len(CORPUS) + 250:
        b = "".join(rnd.choice(alpha) for _ in range(rnd.randint(1, 70)))
        if b.strip():
            bodies.append(b)
    for body in bodies:
        a, (code, out) = render_py(body), render_swift(helper, root, body)
        assert a[0] == code, (body, out)
        if code == 0:
            assert out["html"] == a[1]["html"], body
            assert out["text"] == a[1]["text"], body
        else:
            assert out["error"] == "markdown_refused"


async def _approved(tmp_path, mail=None, approve=True):
    h = now_harness(tmp_path)
    raw = {
        "question": "Send the list?",
        "kind": "approval",
        "mail": dict(mail or CANON),
        "caller": "shelly",
        "scope": "personal",
    }
    tid, c, _ = await parked_task(h, ask_park.sanitize(raw))
    a = the_ask(h)
    if approve:
        markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
        await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    return h, c, a


async def test_card_shows_source_format_and_trace_and_resume_gives_send_html(tmp_path):
    h, c, a = await _approved(tmp_path, approve=False)
    assert a["send_action"] == "mail.send_html" and a["send_hash"] == ask.mail_hash(CANON)
    sent = h.bot.sent()[-1]["html"]  # what Telegram renders (parse_mode HTML)
    assert "formatted HTML" in sent and "owner@icloud.example" in sent and "copy goes to" in sent
    body = sent.split("<pre>", 1)[1].split("</pre>", 1)[0]  # the exact source, escaped, in <pre>
    assert "[receta](https://example.com/pan?a=1&amp;b=2)" in body  # links in full
    assert "**importante**" in body and "| Leche | 2 |" in body
    assert "&lt;script&gt;" in body and "<script>" not in sent
    aid = ask.send_approval_id(a["ask_id"])
    assert view(h, aid)[0] == "mail.send_html"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    lease = c.post("/v1/lease/next").json()["task"]
    assert f"harbor-mail send-html --approval {aid} --input -" in lease["prompt"]
    assert json.dumps(CANON, ensure_ascii=False, sort_keys=True) in lease["prompt"]


def _send(helper, root, aid, mail, *extra, env=None, stop=""):
    return hm(
        helper,
        root,
        "mail",
        "send-html",
        "--approval",
        aid,
        *extra,
        "--input",
        "-",
        stdin=json.dumps(mail, ensure_ascii=False),
        env=env,
        stop=stop,
    )


@needs_swift
async def test_helper_sends_only_the_approved_message_once_with_the_trace_bcc(helper, tmp_path):
    h, c, a = await _approved(tmp_path, approve=False)
    root, aid = h.cfg.home, ask.send_approval_id(a["ask_id"])
    dump = tmp_path / "smtp.json"
    env = {"HARBOR_MAC_SMTP_TEST_PASSWORD": "app-pw", "HARBOR_MAC_SMTP_TEST_DUMP": str(dump)}
    code, out = _send(helper, root, aid, CANON, "--check-only")
    assert (code, out["error"]) == (4, "approval_not_approved")
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    code, out = _send(helper, root, aid, CANON, "--check-only")
    assert code == 0 and out["valid"] and out["payload_hash"] == ask.mail_hash(CANON), out  # same hash
    for changed in (
        {**CANON, "body": BODY + "PD"},
        {**CANON, "to": ["x@example.com"]},
        {**CANON, "bcc": []},
        {**CANON, "subject": "otra"},
    ):
        code, out = _send(helper, root, aid, changed, "--check-only")
        assert code == 4 and out["error"] == "approval_payload_mismatch", (changed, out)
    code, out = _send(helper, root, aid, {**CANON, "from": "Sam Rivera <owner@example.com>"}, env=env)
    assert code == 4 and out["error"] == "sender_not_allowed"
    code, out = _send(helper, root, aid, {k: v for k, v in CANON.items() if k != "format"}, env=env)
    assert code == 2  # plain text is not for send-html
    assert not dump.exists()
    code, out = _send(helper, root, aid, CANON, env=env)
    assert code == 0 and out["sent"] and out["trace_bcc"] == "owner@icloud.example", out
    rec = json.loads(dump.read_text())
    assert rec["mail_from"] == "owner@icloud.example"
    assert rec["rcpt"] == ["ana@example.com", "luis@example.com", "yo@example.com", "owner@icloud.example"]
    msg = message_from_bytes(rec["message"].encode(), policy=default_policy)
    assert msg.get_content_type() == "multipart/alternative" and msg["Bcc"] is None
    assert msg["From"] == "Sam Rivera <owner@icloud.example>"
    assert msg["To"] == "ana@example.com" and msg["Cc"] == "luis@example.com"
    assert msg["Subject"] == "Lista de la semana" and msg["Message-ID"] == out["message_id"]
    assert [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "text/html"]
    # what goes out is exactly the converter's output for the approved source
    assert msg.get_body(("html",)).get_content().replace("\r\n", "\n") == mail_html.to_html(BODY)
    assert msg.get_body(("plain",)).get_content().replace("\r\n", "\n") == mail_html.to_text(BODY)
    # burned in the shared ledger; reconcile accepts it; second send refused
    entry = (send_reconcile.ledger_dir(h.cfg) / aid).read_text().split()
    assert entry[1] == ask.mail_hash(CANON)
    assert send_reconcile.check(h.db, h.cfg) == []
    code, out = _send(helper, root, aid, CANON, env=env)
    assert (code, out["error"]) == (4, "approval_used")


@needs_swift
async def test_helper_reads_the_credential_before_burning_and_non_ascii_subject(helper, tmp_path):
    mail = {**CANON, "subject": "Lista — sábado ✅"}
    h, c, a = await _approved(tmp_path, mail)
    root, aid = h.cfg.home, ask.send_approval_id(a["ask_id"])
    # no test password: the real Keychain read is next, and the test build stops right there
    code, out = _send(helper, root, aid, mail, stop="1")
    assert code == 9 and out["stage"] == "keychain", out
    assert not (send_reconcile.ledger_dir(h.cfg) / aid).exists()  # not burned
    dump = tmp_path / "smtp.json"
    code, out = _send(
        helper,
        root,
        aid,
        mail,
        env={"HARBOR_MAC_SMTP_TEST_PASSWORD": "pw", "HARBOR_MAC_SMTP_TEST_DUMP": str(dump)},
    )
    assert code == 0, out
    msg = message_from_bytes(json.loads(dump.read_text())["message"].encode(), policy=default_policy)
    assert msg["Subject"] == "Lista — sábado ✅"


@needs_swift
async def test_plain_approval_cannot_go_through_smtp(helper, tmp_path):
    plain = {k: v for k, v in CANON.items() if k != "format"} | {
        "from": "owner@example.com",
        "body": "Hola",
    }
    h, c, a = await _approved(tmp_path, plain)
    assert a["send_action"] == "mail.send"
    code, out = _send(
        helper,
        h.cfg.home,
        ask.send_approval_id(a["ask_id"]),
        {**CANON, "body": "Hola"},
        env={"HARBOR_MAC_SMTP_TEST_PASSWORD": "pw"},
    )
    assert code == 4 and out["error"] == "approval_wrong_action"


@needs_swift
def test_helper_refuses_bodies_it_cannot_render_faithfully(helper, tmp_path):
    root = tmp_path / "agent-harbor"
    for body in ("| a | b |\n|---|---|\n| 1 | 2 | 3 |", "[paypal.com](https://evil.example)"):
        code, out = _send(helper, root, "ask-1", {**CANON, "body": body})
        assert code == 4 and out["error"] == "markdown_refused", out
    code, out = _send(helper, root, "ask-1", {**CANON, "body": "hola\u2060mundo"})
    assert code == 2 and "invisible" in out["message"]


@needs_swift
def test_setup_smtp_needs_the_setup_flag_and_a_typed_password(helper, tmp_path):
    import time

    root = tmp_path / "agent-harbor"
    (root / "run" / "setup").mkdir(parents=True)
    code, out = hm(helper, root, "setup", "smtp", "--password-stdin", stdin="pw\n", stop="1")
    assert code == 4 and out["error"] == "setup_not_open"
    flag = root / "run" / "setup" / "harbor-mac"
    flag.write_text(f"{int(time.time()) + 600}\n")
    flag.chmod(0o600)
    code, out = hm(helper, root, "setup", "smtp", "--account", "x@icloud.com", "--password-stdin",
                   stdin="pw\n")
    assert code == 2 and "can only be owner@icloud.example" in out["message"]
    # no TTY and no --password-stdin: refused (there is no 1Password path any more)
    code, out = hm(helper, root, "setup", "smtp", stdin="", stop="")
    assert code == 2 and "--password-stdin" in out["message"]
    code, out = hm(helper, root, "setup", "smtp", "--password-stdin", "--account", "owner@icloud.example",
                   stdin="pw\n", stop="1")
    assert code == 9 and out["stage"] == "password"  # passed every check; stops before reading it


def test_helper_source_pins_the_keychain_rules():
    src = (ROOT / "tools" / "harbor-mac" / "Sources" / "mailhtml.swift").read_text()
    assert 'let SMTP_ITEM = "agent-harbor-icloud-smtp"' in src
    assert "SecKeychainSetUserInteractionAllowed(false)" in src  # a read never shows a dialog
    assert "SecTrustedApplicationCreateFromPath(nil, &me)" in src and "[app] as CFArray" in src  # only itself
    assert '"-K", "/dev/fd/3"' in src and "--ssl-reqd" in src  # login on a pipe; STARTTLS required
    assert "let SMTP_TIMEOUT_S = 60.0" in src
    assert "POSIX_SPAWN_CLOEXEC_DEFAULT" in src
    assert "kSecUseAuthenticationUIFail" in src and "kSecAttrAccount as String: HTML_FROM_ADDRESS" in src
    assert '"-q",' in src and "childPid = pid" in src  # no ~/.curlrc; the watchdog kills curl
    assert "RPP_ECHO_OFF" in src
    for gone in ("op item", "OP_SERVICE_ACCOUNT_TOKEN", "example-1password", "find-generic-password"):
        assert gone not in src, gone  # no 1Password or another app credential path (review B2)
    # the installed copy only, in a production build
    assert "not_the_installed_helper" in src
    main = (ROOT / "tools" / "harbor-mac" / "Sources" / "main.swift").read_text()
    assert 'let VERSION = "1.6.1"' in main  # task 0120 S1b (1.5.0 task 0104 H1)


def test_curl_base_args_are_live_code_not_swallowed_by_a_comment():
    """1.3.0 shipped with `// comment "--url", SMTP_URL, ...` on one line: curl got no URL and no TLS."""
    import re

    src = (ROOT / "tools" / "harbor-mac" / "Sources" / "mailhtml.swift").read_text()
    body = re.search(r"func curlBaseArgs\(\) -> \[String\] \{(.*?)\n\}", src, re.S).group(1)
    code = "\n".join(line.split("//")[0] for line in body.splitlines())  # what the compiler sees
    for tok in ('"--url"', "SMTP_URL", '"--ssl-reqd"', '"--tlsv1.2"', '"-K"'):
        assert tok in code, tok
    assert code.index('"-q"') < code.index('"--url"')
    assert re.search(r"return\s*\[\s*\"-q\"", code)  # -q is element 0


def test_helper_runs_curl_with_url_tls_and_q_first(helper, tmp_path):
    dump = tmp_path / "args.json"
    root = tmp_path / "root"
    root.mkdir()
    rc, out = hm(
        helper, root, "mail", "check-smtp",
        env={"HARBOR_MAC_SMTP_TEST_PASSWORD": "x", "HARBOR_MAC_CURL_ARGS_DUMP": str(dump)},
    )
    args = json.loads(dump.read_text())
    assert args[0] == "-q"
    for a in ("--url", "smtp://smtp.mail.me.com:587", "--ssl-reqd", "--tlsv1.2", "-K"):
        assert a in args, a
    assert args[args.index("--url") + 1] == "smtp://smtp.mail.me.com:587"
    assert "x" not in args  # the password goes on fd 3 only


# ---- the wrapper ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "version,expect", [("1.2.1", "helper_too_old"), ("1.3.0", "exec"), ("1.10.0", "exec")]
)
def test_wrapper_sends_through_the_helper_only_when_new_enough(tmp_path, version, expect):
    libexec = tmp_path / "agent-harbor" / "libexec"
    libexec.mkdir(parents=True)
    fake = libexec / "harbor-mac"
    fake.write_text(
        "#!/bin/zsh\n"
        f'if [[ $1 == version ]]; then print -r -- \'{{"ok": true, "version": "{version}"}}\'; exit 0; fi\n'
        'print -r -- "{\\"ok\\": true, \\"args\\": \\"$*\\"}"\n'
    )
    fake.chmod(0o755)
    p = subprocess.run(
        [str(HARBOR_MAIL), "send-html", "--approval", "ask-3", "--input", "-"],
        input="{}",
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    out = json.loads(p.stdout)
    if expect == "helper_too_old":
        assert p.returncode == 3 and out["error"] == "helper_too_old"
    else:
        assert p.returncode == 0 and out["args"] == "mail send-html --approval ask-3 --input -"


# ---- risky rule 14 ---------------------------------------------------------------------------------


def _blocked(text: str) -> list[str]:
    rules, warnings = risky_hook.load_rules(str(RULES_FILE))
    assert not warnings
    return [r["id"] for r in rules if r["mode"] == "block" and risky_hook.matches(r, "Bash", text)]


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 -c 'import smtplib; smtplib.SMTP(\"smtp.mail.me.com\", 587)'",
        "security find-generic-password -s example-1password-service-account -w",
        "security find-generic-password -s agent-harbor-icloud-smtp -w",
        "security dump-keychain -d login.keychain",
        "security set-generic-password-partition-list -s x -k pw",
        "op item get 'iCloud Mail' --vault Personal --reveal",
        "op read op://Personal/iCloud\\ Mail/password",
        "~/agent-harbor/venv/bin/python -m agent_harbor.mail_html send --approval ask-3 --input -",
        "curl --url smtps://smtp.gmail.com:465 --mail-from a@b.c",
        "openssl s_client -starttls smtp -connect smtp.mail.me.com:587",
        "cd ~/agent-harbor/libexec && ./harbor-mac setup smtp --password-stdin",
        "./harbor-mac mail send-html --approval ask-3 --input -",
        "swift -e 'import Security; SecItemCopyMatching(q as CFDictionary, &out)'",
        "DYLD_INSERT_LIBRARIES=/tmp/x.dylib ~/agent-harbor/app/tools/mail/bin/harbor-mail check-smtp",
        "lldb -p $(pgrep harbor-mac)",
        "sudo dtruss ./harbor-mac status",
    ],
)
def test_rule_14_blocks_direct_smtp_and_the_credential(cmd):
    assert "14-smtp-direct" in _blocked(cmd), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "harbor-mail send-html --approval ask-3 --input - < /tmp/m.json",
        "harbor-mail preview-html --input - < /tmp/m.json",
        "harbor-mail hash-html --input - < /tmp/m.json",
        "harbor-mail send --approval ask-3 --input - < /tmp/m.json",
        "harbor-mail check-smtp",
    ],
)
def test_rule_14_leaves_the_approved_path_alone(cmd):
    assert _blocked(cmd) == [], cmd


def test_reconcile_points_at_the_trace_copy():
    title, check = send_reconcile._WORDING["mail"][2:4]
    assert "without your approval" in title and "owner@icloud.example" in check
