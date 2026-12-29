"""Formatted (HTML) email from a chat session: the Markdown converter, the checks and the preview
(task 0073, the design notes; release 2 review fixes).

Sending is NOT done here (release 2 review, finding B1). The signed harbor-mac helper (1.3.0+) does
it: `harbor-mac mail send-html --approval A --input -` re-checks the approval exactly like `mail send`
(view, hash, single use, ledger), renders the SAME Markdown with its own port of this converter, and
sends one multipart/alternative message over iCloud's SMTP server (smtp.mail.me.com:587, STARTTLS)
with the credential from the Keychain item `agent-harbor-icloud-smtp`, whose access list holds only
the installed helper. No Python process reads the credential or any 1Password token any more.

What is hashed is the Markdown SOURCE (plus recipients, subject, from and the format); what is sent
is derived from it deterministically by the helper. This module is the reference implementation of
that derivation: `to_html` / `to_text` here and `renderHTML` / `renderText` in
tools/harbor-mac/Sources/main.swift must give byte-identical output (tests/test_mail_html.py runs a
corpus and a fuzz set through both). Change one, change the other in the same commit.

Portability rules (so Python `re` and ICU agree): no \\s, \\w, \\d or flags in the patterns, only
explicit classes; whitespace inside a line is space or tab; the checks refuse control characters,
C1 controls and U+2028/2029 in a formatted body (ask.check_mail), so `.` means the same thing in both.

Body: simple Markdown (headings, bold, italics, lists, links, tables, quotes, code, backslash
escapes). Raw HTML is escaped, never passed through; only http(s) and mailto links become links.
Refused (MarkdownError, at approval time and again in the helper): a table row with more cells than
its header (the extra cells would be invisible in the HTML), and a link whose text looks like a web
or email address that is not where the link goes.

CLI (wrapper `harbor-mail hash-html | preview-html`): `hash` and `preview` only; one JSON object
out; exit 0 ok, 2 usage, 4 refused.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys

from agent_harbor import ask
from agent_harbor.personal import SETTINGS

TRACE_BCC = SETTINGS.mail_icloud  # every formatted email is Bcc'd here by the helper (a trace)


class Fail(Exception):
    def __init__(self, code: int, error: str, message: str = ""):
        super().__init__(error)
        self.code, self.error, self.message = code, error, message


class MarkdownError(ValueError):
    """The body cannot be converted faithfully; the message says why (shown to Shelly)."""


# ---- Markdown -> HTML / plain text (deterministic, no raw HTML) -------------------------------------

_WORD = "0-9A-Za-z_\u00c0-\u024f"  # a word character, the same set in Python and ICU
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^) \t\n]+)\)")
_CODE = re.compile(r"`([^`\n]+)`")
_ESC = re.compile(r"\\([!-/:-@\[-`{-~])")  # a backslash before ASCII punctuation: the character itself
_BOLD = re.compile(r"\*\*(?=[^ \t])(.+?)(?<=[^ \t])\*\*|__(?=[^ \t])(.+?)(?<=[^ \t])__")
_ITAL = re.compile(
    rf"(?<![{_WORD}*])\*(?=[^ \t])([^*\n]+?)(?<=[^ \t])\*(?![{_WORD}*])"
    rf"|(?<![{_WORD}])_(?=[^ \t])([^_\n]+?)(?<=[^ \t])_(?![{_WORD}])"
)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_UL = re.compile(r"^[ \t]*[-*+][ \t]+(.*)$")
# 1-3 digits only (review S3): "2026. was a good year" is a paragraph, not item 2026
_OL = re.compile(r"^[ \t]*([0-9]{1,3})[.)][ \t]+(.*)$")
_HR = re.compile(r"^[ \t]*(?:-[ \t]*){3,}$|^[ \t]*(?:\*[ \t]*){3,}$|^[ \t]*(?:_[ \t]*){3,}$")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$")
_QUOTE = re.compile(r"^[ \t]*>[ \t]?(.*)$")
_HOLE = re.compile("\x00([0-9]+)\x00")
WS = " \t"

_STYLE = {
    "body": "font-family:-apple-system,BlinkMacSystemFont,'Helvetica Neue',Helvetica,Arial,sans-serif;"
    "font-size:15px;line-height:1.5;color:#1d1d1f;",
    "table": "border-collapse:collapse;margin:8px 0;",
    "th": "border:1px solid #c7c7cc;padding:4px 8px;background:#f2f2f7;text-align:left;",
    "td": "border:1px solid #c7c7cc;padding:4px 8px;text-align:left;",
    "blockquote": "margin:8px 0;padding-left:12px;border-left:3px solid #c7c7cc;color:#515154;",
    "code": "font-family:Menlo,Consolas,monospace;font-size:13px;background:#f2f2f7;padding:0 3px;",
}


def _esc(s: str, quote: bool = False) -> str:
    """html.escape, spelled out (the helper has the same table)."""
    return html.escape(s, quote=quote)


def _ascii_lower(s: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)


def safe_url(url: str) -> bool:
    """http(s):// or mailto:, then no space, tab, quote, angle bracket, parenthesis or NUL."""
    low = _ascii_lower(url)
    for p in ("https://", "http://", "mailto:"):
        if low.startswith(p) and len(url) > len(p):
            return not any(c in " \t<>\"'()\x00\n" for c in url)
    return False


# --- deceptive link text (review S3) ---

# file names whose extension is not a domain people would read as one (.zip and .mov ARE real TLDs
# used for phishing, so they stay "domain-like")
_FILE_EXT = {
    "pdf",
    "doc",
    "docx",
    "xls",
    "xlsx",
    "ppt",
    "pptx",
    "csv",
    "txt",
    "rtf",
    "jpg",
    "jpeg",
    "png",
    "gif",
    "heic",
    "webp",
    "svg",
    "md",
    "json",
    "xml",
    "html",
    "htm",
    "mp3",
    "mp4",
    "m4a",
    "wav",
    "key",
    "pages",
    "numbers",
    "py",
    "js",
    "ts",
    "sh",
    "ics",
    "vcf",
    "eml",
}
_STRIP = "()[]<>\"'.,;:!?*_`"


def _tld_ok(t: str) -> bool:
    return 2 <= len(t) <= 63 and all(("a" <= c <= "z") or ("A" <= c <= "Z") or ord(c) > 127 for c in t)


def _host_of_word(word: str) -> str | None:
    """The host a word of link text reads as (lowercase ASCII), or None if it does not look like
    a web address. "https://x/y", "www.paypal.com", "paypal.com/login" and "bank.mx" do; "e.g.",
    "3.5", "St. Louis" and "report.pdf" do not."""
    rest, scheme = word, False
    i = rest.find("://")
    if i > 0 and all(c.isascii() and (c.isalnum() or c in "+.-") for c in rest[:i]):
        rest, scheme = rest[i + 3 :], True
    for sep in "/?#":
        rest = rest.split(sep, 1)[0]
    rest = rest.rsplit("@", 1)[-1]  # user@host in a URL-looking word: the host is what counts
    rest = rest.split(":", 1)[0]
    host = _ascii_lower(rest).rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if scheme:
        return host or None
    parts = host.split(".")
    if len(parts) < 2 or any(not p for p in parts) or not _tld_ok(parts[-1]):
        return None
    if len(parts) == 2 and parts[-1] in _FILE_EXT:
        return None
    return host


def _href_host(url: str) -> str:
    low = _ascii_lower(url)
    if low.startswith("mailto:"):
        addr = url[7:].split("?", 1)[0]
        return _ascii_lower(addr.rsplit("@", 1)[-1]).rstrip(".")
    rest = url.split("://", 1)[1]
    for sep in "/?#":
        rest = rest.split(sep, 1)[0]
    rest = rest.rsplit("@", 1)[-1].split(":", 1)[0]
    host = _ascii_lower(rest).rstrip(".")
    return host[4:] if host.startswith("www.") else host


def check_link_text(label: str, url: str) -> None:
    """Raise MarkdownError when a word of the link text reads as an address that is not the link's
    target (the classic 'paypal.com' -> evil.example). A subdomain of the shown domain is fine."""
    target = _href_host(url)
    mailto = _ascii_lower(url).startswith("mailto:")
    for raw in re.split(r"[ \t]+", label):
        word = raw.strip(_STRIP)
        if not word:
            continue
        at = word.count("@")
        if at == 1 and "://" not in word and "/" not in word:
            local, dom = word.split("@")
            dhost = _host_of_word(dom) if local else None
            if dhost is None:
                continue
            addr = _ascii_lower(url[7:].split("?", 1)[0]) if mailto else ""
            if not mailto or addr != _ascii_lower(word):
                raise MarkdownError(
                    f"the link text {word!r} looks like an email address but the link goes to "
                    f"{url[:120]!r}; use the real address as the text, or plain words"
                )
            continue
        host = _host_of_word(word)
        if host is None:
            continue
        if not (target == host or target.endswith("." + host)):
            raise MarkdownError(
                f"the link text {word!r} looks like a web address but the link goes to "
                f"{target or url[:120]!r}; use the real address as the text, or plain words"
            )


# --- inline ---


class _Holes:
    """Placeholders \\x00n\\x00 for pieces already converted (code spans, escapes, links), so
    emphasis never reaches inside them. `html[n]` is the converted piece, `raw[n]` the text."""

    def __init__(self) -> None:
        self.html: list[str] = []
        self.raw: list[str] = []

    def put(self, converted: str, raw: str) -> str:
        self.html.append(converted)
        self.raw.append(raw)
        return f"\x00{len(self.html) - 1}\x00"

    def fill(self, s: str, raw: bool = False) -> str:
        src = self.raw if raw else self.html
        for _ in range(4):  # pieces can hold pieces (a code span in a link's text): fill until done
            if "\x00" not in s:
                break
            s = _HOLE.sub(lambda m: src[int(m.group(1))], s)
        return s


def _emphasis(s: str) -> str:
    s = _BOLD.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", s)
    return _ITAL.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", s)


def _inline(text: str) -> str:
    """One line of Markdown to HTML. Order: code spans, backslash escapes, links, then emphasis on
    the escaped rest; converted pieces wait in placeholders."""
    h = _Holes()
    text = text.replace("\x00", "")
    text = _CODE.sub(
        lambda m: h.put(f'<code style="{_STYLE["code"]}">{_esc(m.group(1))}</code>', m.group(1)), text
    )
    text = _ESC.sub(lambda m: h.put(_esc(m.group(1)), m.group(1)), text)

    def link(m):
        label, url = m.group(1), m.group(2)
        if not safe_url(url):
            return m.group(0)  # left as typed (escaped below); the card shows it as is
        check_link_text(h.fill(label, raw=True), url)
        inner = h.fill(_emphasis(_esc(label)))
        return h.put(f'<a href="{_esc(url, quote=True)}">{inner}</a>', h.fill(label, raw=True))

    text = _LINK.sub(link, text)
    return h.fill(_emphasis(_esc(text)))


def _inline_text(text: str) -> str:
    """One line for the plain-text part: markers removed, links as 'text (url)'."""
    h = _Holes()
    text = text.replace("\x00", "")
    text = _CODE.sub(lambda m: h.put(m.group(1), m.group(1)), text)
    text = _ESC.sub(lambda m: h.put(m.group(1), m.group(1)), text)

    def link(m):
        label, url = m.group(1), m.group(2)
        shown = h.fill(label, raw=True)
        bare = url[7:] if _ascii_lower(url).startswith("mailto:") else url
        if shown.strip(WS) in (url, bare):
            return h.put(shown, shown)
        return h.put(f"{shown} ({bare})", shown)

    text = _LINK.sub(link, text)
    text = _BOLD.sub(lambda m: m.group(1) or m.group(2), text)
    text = _ITAL.sub(lambda m: m.group(1) or m.group(2), text)
    return h.fill(text)


# --- blocks ---


def _cells(line: str) -> list[str]:
    """Cells of a table row; a backslash-escaped pipe stays in its cell (as `\\|`, shown as `|`)."""
    s = line.strip(WS)
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, i = [], "", 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur += "\\|"
            i += 2
            continue
        if c == "|":
            cells.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    cells.append(cur)
    return [c.strip(WS) for c in cells]


def _lines(src: str) -> list[str]:
    return src.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _is_table_start(lines: list[str], i: int) -> bool:
    return "|" in lines[i] and i + 1 < len(lines) and bool(_TABLE_SEP.match(lines[i + 1]))


def _blocks(src: str):
    """Yield (kind, payload) blocks: heading (level, text), ul (items), ol ([(n, text)]), table
    (header, rows), quote (lines), hr, para (lines)."""
    lines = _lines(src)
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip(WS):
            i += 1
            continue
        if m := _HEADING.match(line):
            yield "heading", (len(m.group(1)), m.group(2))
            i += 1
            continue
        if _HR.match(line):
            yield "hr", None
            i += 1
            continue
        if _is_table_start(lines, i):
            header, rows = _cells(line), []
            i += 2
            while i < n and lines[i].strip(WS) and "|" in lines[i]:
                rows.append(_cells(lines[i]))
                i += 1
            yield "table", (header, rows)
            continue
        kind = "ul" if _UL.match(line) else "ol" if _OL.match(line) else None
        if kind:
            rx = _UL if kind == "ul" else _OL
            items: list = []
            while i < n and (m := rx.match(lines[i])):
                items.append([m.group(1)] if kind == "ul" else [int(m.group(1)), m.group(2)])
                i += 1
                # an indented continuation line belongs to the item above
                while (
                    i < n
                    and lines[i].startswith(("  ", "\t"))
                    and lines[i].strip(WS)
                    and not _UL.match(lines[i])
                    and not _OL.match(lines[i])
                ):
                    items[-1][-1] += "\n" + lines[i].strip(WS)
                    i += 1
            yield kind, items
            continue
        if _QUOTE.match(line):
            q = []
            while i < n and (m := _QUOTE.match(lines[i])):
                q.append(m.group(1))
                i += 1
            yield "quote", q
            continue
        para = []
        while (
            i < n
            and lines[i].strip(WS)
            and not (
                _HEADING.match(lines[i])
                or _HR.match(lines[i])
                or _UL.match(lines[i])
                or _OL.match(lines[i])
                or _QUOTE.match(lines[i])
                or _is_table_start(lines, i)
            )
        ):
            para.append(lines[i])
            i += 1
        yield "para", para


def _multi(text: str) -> str:
    return "<br>".join(_inline(x) for x in text.split("\n"))


def to_html(src: str) -> str:
    """The HTML part: a small, email-safe document with inline styles. Raises MarkdownError."""
    out: list[str] = []
    for kind, p in _blocks(src):
        if kind == "heading":
            level, text = p
            out.append(f"<h{level}>{_inline(text)}</h{level}>")
        elif kind == "hr":
            out.append('<hr style="border:none;border-top:1px solid #c7c7cc;">')
        elif kind == "ul":
            out.append("<ul>" + "".join(f"<li>{_multi(it[0])}</li>" for it in p) + "</ul>")
        elif kind == "ol":  # the numbers as written (review S3): "3." stays 3
            out.append("<ol>" + "".join(f'<li value="{num}">{_multi(t)}</li>' for num, t in p) + "</ol>")
        elif kind == "table":
            header, rows = p
            width = len(header)
            for r in rows:
                if len(r) > width:  # review S3: extra cells would not be shown
                    raise MarkdownError(
                        f"a table row has {len(r)} cells but the header has {width}; add header cells "
                        "or escape a | inside a cell as \\|"
                    )
            th = "".join(f'<th style="{_STYLE["th"]}">{_inline(c)}</th>' for c in header)
            body = "".join(
                "<tr>"
                + "".join(
                    f'<td style="{_STYLE["td"]}">{_inline(c)}</td>' for c in r + [""] * (width - len(r))
                )
                + "</tr>"
                for r in rows
            )
            out.append(
                f'<table style="{_STYLE["table"]}"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>'
            )
        elif kind == "quote":
            out.append(
                f'<blockquote style="{_STYLE["blockquote"]}">'
                + "<br>".join(_inline(x) for x in p)
                + "</blockquote>"
            )
        else:
            out.append(f"<p>{'<br>'.join(_inline(x) for x in p)}</p>")
    return (
        '<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head>'
        f'<body style="{_STYLE["body"]}">\n' + "\n".join(out) + "\n</body></html>\n"
    )


def to_text(src: str) -> str:
    """The plain-text part: the source without Markdown markers; links as 'text (url)'."""
    out = []
    for line in _lines(src):
        if m := _HEADING.match(line):
            line = m.group(2)
        elif _TABLE_SEP.match(line) and "-" in line:
            continue
        out.append(_inline_text(line).rstrip(WS))
    return "\n".join(out).strip("\n") + "\n"


def check_markdown(src: str) -> str | None:
    """None, or why this body cannot be sent formatted (ask.check_mail calls it at approval time)."""
    try:
        to_html(src)
    except MarkdownError as e:
        return str(e)
    return None


# ---- CLI (hash and preview only; sending is the helper's) ------------------------------------------------


def _read_mail(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        raise Fail(2, "usage", "stdin must be the email as JSON") from None
    if isinstance(data, dict) and "format" not in data:
        data = {**data, "format": "html"}  # *-html: formatted unless it says otherwise
    m, why = ask.check_mail(data)
    if m is None:
        raise Fail(2, "usage", why or "invalid email")
    if m.get("format") != "html":
        raise Fail(2, "usage", "this is for formatted mail; use harbor-mail send for plain text")
    return m


def run(argv: list[str], stdin: str) -> dict:
    p = argparse.ArgumentParser(prog="harbor-mail", add_help=False)
    p.add_argument("cmd", choices=["hash", "preview"])
    p.add_argument("--input")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        raise Fail(2, "usage", "harbor-mail hash-html|preview-html --input -") from None
    if a.input != "-":
        raise Fail(2, "usage", "pass the email as JSON on stdin with --input -")
    m = _read_mail(stdin)
    if a.cmd == "hash":
        return {"ok": True, "action": ask.MAIL_HTML_ACTION, "payload_hash": ask.mail_hash(m), "mail": m}
    return {
        "ok": True,
        "from": m["from"],
        "bcc_trace": TRACE_BCC,
        "text": to_text(m["body"]),
        "html": to_html(m["body"]),
    }


def main(argv: list[str] | None = None, stdin=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        raw = (stdin or sys.stdin).read() if "--input" in argv else ""
        out, code = run(argv, raw), 0
    except Fail as e:
        out, code = {"ok": False, "error": e.error, **({"message": e.message} if e.message else {})}, e.code
    except MarkdownError as e:
        out, code = {"ok": False, "error": "markdown_refused", "message": str(e)}, 4
    print(json.dumps(out, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
