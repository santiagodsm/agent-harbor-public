"""Task 0018: markdown -> Telegram HTML, splitting, parse-error fallback, edit path."""

from __future__ import annotations

import re

from phase1_helpers import AUTH, FakeBot, Harness
from telegram.error import BadRequest

from agent_harbor.gateway.tg_format import SAFE_LIMIT, html_to_plain, render_chunks, to_html, visible_len

# Tags Telegram accepts in parse_mode=HTML (the ones the converter can produce, plus a few).
TELEGRAM_TAGS = {"b", "i", "s", "u", "code", "pre", "a", "blockquote"}
TAG = re.compile(r"<(/?)([a-z]+)([^<>]*)>")


def assert_valid_chunk(h: str) -> None:
    """Tiny validator: only known tags, properly nested and closed; no stray '<' or '&'; no
    entity cut in half."""
    stack = []
    for m in TAG.finditer(h):
        closing, name = m.group(1), m.group(2)
        assert name in TELEGRAM_TAGS, h
        if closing:
            assert stack and stack.pop() == name, f"unbalanced {name} in {h[:200]!r}"
        else:
            stack.append(name)
    assert not stack, f"unclosed {stack} in {h[-200:]!r}"
    text = TAG.sub("", h)
    assert "<" not in text and ">" not in text
    assert not re.search(r"&(?!(?:amp|lt|gt|quot|#x27|#\d+);)", text), "raw or cut entity"


ACCEPTANCE_MD = (
    "**Done.** Backup checked.\n"
    "\n"
    "- disk ok\n"
    "- 2 < 3 & rising\n"
    "\n"
    "```bash\n"
    'ls -la | grep "a<b"\n'
    "```\n"
    "See [the log](https://example.com/log?a=1&b=2) for x < y & z."
)
ACCEPTANCE_HTML = (
    "<b>Done.</b> Backup checked.\n"
    "\n"
    "• disk ok\n"
    "• 2 &lt; 3 &amp; rising\n"
    "\n"
    '<pre><code class="language-bash">ls -la | grep "a&lt;b"</code></pre>\n'
    'See <a href="https://example.com/log?a=1&amp;b=2">the log</a> for x &lt; y &amp; z.'
)


def test_acceptance_case_exact_html():
    assert to_html(ACCEPTANCE_MD) == ACCEPTANCE_HTML
    assert_valid_chunk(ACCEPTANCE_HTML)


def test_snake_case_paths_and_urls_untouched():
    s = "use my_var_name, file_path/to_x.py, __init__.py and https://x.com/a_b_c_d/*x*"
    assert to_html(s) == s
    assert to_html("2*3*4 and a * b * c") == "2*3*4 and a * b * c"
    assert to_html("*it*, _it_. and __b__") == "<i>it</i>, <i>it</i>. and <b>b</b>"


def test_unmatched_markers_stay_literal():
    assert to_html("a ** b and _c and `d") == "a ** b and _c and `d"


def test_escaping_inside_code():
    assert to_html("run `a<b && c>d` now") == "run <code>a&lt;b &amp;&amp; c&gt;d</code> now"
    assert to_html("```\n**x** <y> _z_\n```") == "<pre>**x** &lt;y&gt; _z_</pre>"


def test_header_becomes_bold_line():
    assert to_html("# Title\n### **Sub** & more\n#5 not a header") == (
        "<b>Title</b>\n<b>Sub &amp; more</b>\n#5 not a header"
    )


def test_lists_numbered_and_bullets():
    assert to_html("1. one\n2) two\n  3. three") == "1. one\n2. two\n  3. three"
    assert to_html("* a\n+ b\n  - c\n**bold** start") == "• a\n• b\n  • c\n<b>bold</b> start"


def test_invalid_link_schemes_are_plain_text():
    assert to_html("[x](javascript:alert(1))") == "x"
    assert to_html("[y](ftp://h/f) and [z](docs/a.md)") == "y and z"
    assert to_html('[t](https://h/"x)') == '<a href="https://h/&quot;x">t</a>'
    assert to_html("[m](mailto:a@b.c) [g](tg://user?id=1)") == (
        '<a href="mailto:a@b.c">m</a> <a href="tg://user?id=1">g</a>'
    )


def test_table_rendered_as_pre():
    md = "| Name | Size |\n|---|---:|\n| **a** | 1 |\n| bb<c | 22 |\nafter"
    assert to_html(md) == ("<pre>Name | Size\n-----+-----\na    | 1\nbb&lt;c | 22</pre>\nafter")


def test_blockquote():
    assert to_html("> quoted *x*\n> two\nout") == "<blockquote>quoted <i>x</i>\ntwo</blockquote>\nout"


def test_pilot_messages_render_unchanged():
    s = "🐬 Pilot: #12 shelly-worker: Usage: /project <name>. Paths ~/agent-harbor/data_x & task_0007."
    assert html_to_plain(to_html(s)) == s


def test_split_long_pre_reopens_tags():
    lines = "\n".join(f"line {i} <&> x_y" for i in range(1500))
    md = "intro **bold**\n```python\n" + lines + "\n```\ntail **b**"
    chunks = render_chunks(md)
    assert len(chunks) >= 6
    for c in chunks:
        assert visible_len(c) <= SAFE_LIMIT
        assert_valid_chunk(c)
    for c in chunks[1:-1]:  # every middle chunk sits inside the code block: reopened and closed
        assert c.startswith('<pre><code class="language-python">') and c.endswith("</code></pre>")
    joined = "\n".join(html_to_plain(c) for c in chunks)
    assert joined == html_to_plain(to_html(md))  # nothing lost; cuts were at line breaks


def test_split_without_breaks_inside_bold_and_entities():
    md = "# " + "&" * 9000  # a header is one bold line (emphasis spans are capped at 500 chars)
    chunks = render_chunks(md)
    assert len(chunks) == 3
    for c in chunks:
        assert c.startswith("<b>") and c.endswith("</b>")
        assert_valid_chunk(c)
        assert visible_len(c) <= SAFE_LIMIT
    assert "".join(html_to_plain(c) for c in chunks) == "&" * 9000


def test_split_counts_utf16_units():
    chunks = render_chunks("🐢" * 3000)  # 2 UTF-16 units each
    assert all(visible_len(c) <= SAFE_LIMIT for c in chunks) and len(chunks) == 2


class ParseFailBot(FakeBot):
    """Refuses every HTML send/edit the way Telegram does when it cannot parse entities."""

    async def _post(self, endpoint, data=None, **kwargs):
        if endpoint in ("sendMessage", "editMessageText") and (data or {}).get("parse_mode") == "HTML":
            self.calls.append((endpoint, dict(data)))
            raise BadRequest('Can\'t parse entities: unsupported start tag "x" at byte offset 3')
        return await super()._post(endpoint, data, **kwargs)


def raw_calls(bot, endpoint):
    return [d for e, d in bot.calls if e == endpoint]


async def test_outbox_sends_html(tmp_path):
    h = Harness(tmp_path)
    h.service.reply(AUTH, None, ACCEPTANCE_MD)
    await h.gw.flush_outbox()
    (d,) = raw_calls(h.bot, "sendMessage")
    assert d["parse_mode"] == "HTML" and d["text"] == ACCEPTANCE_HTML


async def test_parse_error_resends_plain_text(tmp_path, caplog):
    h = Harness(tmp_path)
    h.gw.bot = bot = ParseFailBot()
    h.service.reply(AUTH, None, "**hi** <x> & [l](https://e.com) `c_d`")
    assert await h.gw.flush_outbox() == 1
    first, second = raw_calls(bot, "sendMessage")
    assert first["parse_mode"] == "HTML"
    assert not second.get("parse_mode")  # PTB's DEFAULT_NONE: no parse_mode is sent
    assert second["text"] == "hi <x> & l (https://e.com) c_d"  # symbols stripped, nothing lost
    assert [r["status"] for r in h.db.outbound()] == ["sent"]
    assert "resending as plain text" in caplog.text


async def test_other_bad_request_is_not_resent_plain(tmp_path):
    class ChatGoneBot(FakeBot):
        async def _post(self, endpoint, data=None, **kwargs):
            if endpoint == "sendMessage":
                self.calls.append((endpoint, dict(data)))
                raise BadRequest("Chat not found")
            return await super()._post(endpoint, data, **kwargs)

    h = Harness(tmp_path)
    h.gw.bot = bot = ChatGoneBot()
    h.service.reply(AUTH, None, "hello")
    assert await h.gw.flush_outbox() == 0
    assert len(raw_calls(bot, "sendMessage")) == 1
    assert h.db.outbound()[0]["status"] != "sent"


async def test_edit_message_text_path(tmp_path):
    h = Harness(tmp_path)
    await h.gw.edit_formatted(AUTH, 42, "🔴 #3 **svc**: a < b")
    (d,) = raw_calls(h.bot, "editMessageText")
    assert d["parse_mode"] == "HTML" and d["text"] == "🔴 #3 <b>svc</b>: a &lt; b"
    h.gw.bot = bot = ParseFailBot()
    await h.gw.edit_formatted(AUTH, 42, "🔴 #3 **svc**: a < b")
    first, second = raw_calls(bot, "editMessageText")
    assert first["parse_mode"] == "HTML"
    assert not second.get("parse_mode")  # PTB's DEFAULT_NONE: no parse_mode is sent
    assert second["text"] == "🔴 #3 svc: a < b"


def test_chat_prompt_has_formatting_line():
    from agent_harbor.worker import runner_claude

    brief = runner_claude.system_brief({"conversation_title": "Mac mini", "conversation_id": 1}, "mini agent")
    assert "Keep formatting simple: just bold, short lists and code; no tables or nested lists." in brief


# ---- review fixes (task 0018 review) ------------------------------------------------------------

HREF = re.compile(r'<a href="([^"<>]*)">')


def test_separator_only_table_does_not_crash():
    for md in ("|---|---|\n|---|---|", "|---|\n|---|\n|a|", "x\n|-|-|\n|-|-|\n|-|-|"):
        for c in render_chunks(md):
            assert_valid_chunk(c)
    from agent_harbor.gateway.tg_format import _table_text

    assert (
        _table_text(["|---|---|", "|---|---|"]) == "|---|---|\n|---|---|"
    )  # defensive path, no max() on empty


async def test_converter_exception_never_stalls_outbox(tmp_path, monkeypatch, caplog):
    from agent_harbor.gateway import telegram_gateway

    real = telegram_gateway.render_chunks

    def flaky(text, *a, **k):
        if "BOOM" in text:
            raise RuntimeError("converter bug")
        return real(text, *a, **k)

    monkeypatch.setattr(telegram_gateway, "render_chunks", flaky)
    h = Harness(tmp_path)
    h.db.enqueue_outbound(AUTH, None, "BOOM **raw** <x>")
    h.db.enqueue_outbound(AUTH, None, "after **b**")
    assert await h.gw.flush_outbox() == 2
    first, second = raw_calls(h.bot, "sendMessage")
    assert first["text"] == "BOOM **raw** <x>" and not first.get("parse_mode")  # raw, plain
    assert second["parse_mode"] == "HTML" and second["text"] == "after <b>b</b>"
    assert [r["status"] for r in h.db.outbound()] == ["sent", "sent"]
    assert "HTML conversion failed" in caplog.text
    # edit and direct-send paths degrade the same way
    await h.gw.edit_formatted(AUTH, 7, "BOOM edit")
    assert raw_calls(h.bot, "editMessageText")[-1]["text"] == "BOOM edit"
    await h.gw.send_formatted(AUTH, "BOOM direct")
    assert raw_calls(h.bot, "sendMessage")[-1]["text"] == "BOOM direct"


def test_code_placeholders_never_land_in_href():
    for md in ('<http://x`"`>', '[t](http://a`" onclick="`)', "[t](http://a`x`)", '<http://a"b>'):
        h = to_html(md)
        assert_valid_chunk(h)
        for url in HREF.findall(h):
            assert "<" not in url and '"' not in url and "\x00" not in url, h
        assert "\x00" not in h
    # the code span stays code text, outside any attribute
    assert to_html('[t](http://a`" onclick="`)') == '[t](http://a<code>" onclick="</code>)'
    assert "href" not in to_html('<http://x`"`>')


def test_long_adversarial_lines_render_fast():
    import time

    n = 100_000
    for s in ("**a " * (n // 4), "*a " * (n // 3), " _a" * (n // 3), " __a" * (n // 4), "~~a " * (n // 4)):
        t = time.perf_counter()
        chunks = render_chunks(s)
        assert time.perf_counter() - t < 1.0
        assert all(visible_len(c) <= SAFE_LIMIT for c in chunks)
    assert to_html("**" + "x" * 400 + "**") == "<b>" + "x" * 400 + "</b>"  # normal spans still work


class NetFlakyParseFailBot(ParseFailBot):
    """Refuses HTML; the first plain send of the second chunk fails with a network error."""

    def __init__(self):
        super().__init__()
        with self._unfrozen():
            self._failed_once = False

    async def _post(self, endpoint, data=None, **kwargs):
        d = data or {}
        if (
            endpoint == "sendMessage"
            and not d.get("parse_mode")
            and d["text"].startswith("B")
            and not self._failed_once
        ):
            self._failed_once = True
            from telegram.error import NetworkError

            raise NetworkError("connection reset")
        return await super()._post(endpoint, data, **kwargs)


async def test_plain_fallback_is_one_message_per_chunk_and_retry_does_not_duplicate(tmp_path):
    h = Harness(tmp_path)
    h.gw.bot = bot = NetFlakyParseFailBot()

    # two chunks; each full of links, so "text (url)" would overflow one message if all were added
    def links(k):
        return " ".join(
            f"[{'l' * 30}{i:03d}](https://example.com/{k}/{i:04d}/aaaaaaaaaaaaaaaaaaaa)" for i in range(100)
        )

    md = "A " + links("a") + "\n\nB " + links("b")
    assert len(render_chunks(md)) == 2
    h.db.enqueue_outbound(AUTH, None, md)
    assert await h.gw.flush_outbox() == 0  # chunk 1 out, chunk 2 hit the network error
    assert await h.gw.flush_outbox() == 1
    plain = [d["text"] for d in raw_calls(bot, "sendMessage") if not d.get("parse_mode")]
    # the failed B attempt never reached Telegram (not recorded); A is never sent twice
    assert bot._failed_once and [p[0] for p in plain] == ["A", "B"]
    from agent_harbor.gateway.tg_format import TELEGRAM_LIMIT, _units

    assert all(_units(p) <= TELEGRAM_LIMIT for p in plain)
    assert "(https://example.com/a/0000/" in plain[0]  # URLs kept while they fit  # URLs kept while they fit


def test_split_text_counts_utf16_units():
    from agent_harbor.gateway.telegram_gateway import split_text
    from agent_harbor.gateway.tg_format import _units

    parts = split_text("😀" * 3000 + "x" * 10)
    assert all(_units(p) <= 4000 for p in parts) and "".join(parts) == "😀" * 3000 + "x" * 10
    assert split_text("x" * 9000) == ["x" * 4000, "x" * 4000, "x" * 1000]


async def test_legacy_partly_sent_row_finishes_with_old_split(tmp_path):
    from agent_harbor.db.repository import migration_files

    h = Harness(tmp_path)
    text = "**" + "a" * 4500 + "**"  # old split: ["**aaaa...(3998)", "aa...**"]; new split differs
    out_id = h.db.enqueue_outbound(AUTH, None, text)
    with h.db.tx() as c:
        c.execute("UPDATE outbound_message SET chunks_sent=1, telegram_message_id=5 WHERE id=?", (out_id,))
        # the 0012 migration's own UPDATE marks it (as it did on the live DB at deploy time)
        (sql,) = [s for v, _, s in migration_files() if v == 12]
        (update,) = [line for line in sql.splitlines() if line.startswith("UPDATE")]
        c.execute(update)
    assert await h.gw.flush_outbox() == 1
    (d,) = raw_calls(h.bot, "sendMessage")
    assert not d.get("parse_mode") and d["text"] == text[4000:]  # exactly the unsent remainder
    # a row the NEW code partly sent is not legacy: it resumes on the HTML chunks
    out2 = h.db.enqueue_outbound(AUTH, None, "x " * 3000)
    with h.db.tx() as c:
        c.execute("UPDATE outbound_message SET chunks_sent=1 WHERE id=?", (out2,))
    await h.gw.flush_outbox()
    assert raw_calls(h.bot, "sendMessage")[-1]["parse_mode"] == "HTML"


async def test_empty_and_whitespace_renders_never_send_empty(tmp_path):
    from agent_harbor.gateway.tg_format import EMPTY_REPLY

    assert render_chunks("```\n```") == ["```\n```"]  # renders to an empty <pre>: raw text instead
    assert render_chunks("") == [EMPTY_REPLY] and render_chunks("  \n ") == [EMPTY_REPLY]
    assert render_chunks("hi\n```\n```") == ["hi"]  # the empty block is dropped, the rest stays
    h = Harness(tmp_path)
    h.db.enqueue_outbound(AUTH, None, "```\n\n```")
    assert await h.gw.flush_outbox() == 1
    assert raw_calls(h.bot, "sendMessage")[0]["text"].strip()
