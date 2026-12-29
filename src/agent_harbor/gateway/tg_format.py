"""Markdown -> Telegram HTML (task 0018). Standard library only.

Every text the gateway sends (agent replies, Pilot/coordinator messages, incident edits) is stored
as written (markdown or plain text) and converted here at send time, then sent with
parse_mode=HTML. Order matters:

1. Block pass, line by line: fenced code -> <pre> (language -> <pre><code class="language-x">),
   pipe tables -> an aligned <pre> block (Telegram has no tables), blockquotes -> <blockquote>,
   headers -> a bold line, list items -> "• " / "1. ", horizontal rules -> a line.
2. Inline pass per line: code spans, links and bare URLs are cut out first into placeholders (so
   markdown inside them stays literal and underscores in URLs are never italic), then the rest is
   HTML-escaped (& < >), THEN emphasis tags are added. Escaping before tagging means no text from
   the agent can ever become a tag.
3. A line whose inline tags come out unbalanced (overlapping markers such as "**a *b** c*") is
   rendered again without emphasis: Telegram would refuse the whole message otherwise.

split_html() cuts the rendered HTML into chunks Telegram accepts (visible length in UTF-16 units,
the unit Telegram counts) without cutting a tag or an entity; tags open at a cut are closed at the
end of the chunk and reopened at the start of the next one. html_to_plain() is the fallback text
when Telegram still refuses the HTML ("can't parse entities").
"""

from __future__ import annotations

import html
import re

PARSE_MODE = "HTML"
# Telegram's limit is 4096 UTF-16 units after entity parsing; keep a margin.
TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 4000
EMPTY_REPLY = "(empty reply)"
# Emphasis spans are bounded so the lazy regexes stay linear on long lines with many unmatched
# markers (an unbounded "(.+?)" scans to the end of the line from every opener: quadratic).
_SPAN = r"(.{1,500}?)"
ALLOWED_SCHEMES = ("http://", "https://", "tg://", "mailto:")


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def esc_attr(s: str) -> str:
    return html.escape(s, quote=True)


# ---- block level --------------------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([\w+#.-]*)[^`\n]*$")
_HEADER = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_HR = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_BULLET = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_NUMBERED = re.compile(r"^([ \t]*)(\d{1,9})[.)][ \t]+(.*)$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*$")
_HR_TEXT = "──────────"


def _fence_closes(line: str, fence: str) -> bool:
    s = line.strip()
    return len(s) >= len(fence) and set(s) == {fence[0]}


def _indent(ws: str) -> str:
    # nested list items keep a visible indent: two spaces per level (2-4 source columns per level)
    cols = len(ws.replace("\t", "    "))
    return "  " * (cols // 2)


def to_html(md: str) -> str:
    """Markdown (or plain text) -> Telegram HTML."""
    text = (md or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _FENCE_OPEN.match(line)
        if m:
            fence, lang = m.group(1), m.group(2)
            body: list[str] = []
            i += 1
            while i < len(lines) and not _fence_closes(lines[i], fence):
                body.append(lines[i])
                i += 1
            i += 1  # the closing fence; an unclosed fence runs to the end of the message
            code = esc("\n".join(body))
            if not code.strip():
                continue  # an empty block shows nothing; Telegram rejects whitespace-only text
            if lang:
                out.append(f'<pre><code class="language-{esc_attr(lang)}">{code}</code></pre>')
            else:
                out.append(f"<pre>{code}</pre>")
            continue
        if (
            "|" in line
            and not _TABLE_SEP.match(line)  # a separator row is not a header: needs a data row
            and i + 1 < len(lines)
            and _TABLE_SEP.match(lines[i + 1])
        ):
            rows = [line]
            j = i + 1
            while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                rows.append(lines[j])
                j += 1
            out.append("<pre>" + esc(_table_text(rows)) + "</pre>")
            i = j
            continue
        if _QUOTE.match(line):
            quoted = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                quoted.append(_line(_QUOTE.match(lines[i]).group(1)))
                i += 1
            out.append("<blockquote>" + "\n".join(quoted) + "</blockquote>")
            continue
        out.append(_line(line))
        i += 1
    return "\n".join(out).strip("\n")


def _line(line: str) -> str:
    m = _HEADER.match(line)
    if m:
        # the whole line is bold already: bold markers inside it are dropped, not nested
        t = _BOLD_US.sub(r"\1", _BOLD_STAR.sub(r"\1", m.group(2).strip()))
        return f"<b>{inline(t)}</b>"
    if _HR.match(line):
        return _HR_TEXT
    m = _BULLET.match(line)
    if m:
        return f"{_indent(m.group(1))}• {inline(m.group(2))}"
    m = _NUMBERED.match(line)
    if m:
        return f"{_indent(m.group(1))}{m.group(2)}. {inline(m.group(3))}"
    return inline(line)


def _table_cells(row: str) -> list[str]:
    s = row.strip().replace("\\|", "\x01")
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [_plain_cell(c.replace("\x01", "|").strip()) for c in s.split("|")]


def _plain_cell(c: str) -> str:
    c = re.sub(r"\[([^\]\n]+)\]\([^)\s]*\)", r"\1", c)  # [t](u) -> t
    return re.sub(r"\*\*|__|`", "", c)


def _table_text(rows: list[str]) -> str:
    """A pipe table as aligned monospace text (cells padded, separator row as dashes)."""
    parsed = [None if _TABLE_SEP.match(r) else _table_cells(r) for r in rows]
    if all(r is None for r in parsed):  # only separator rows (to_html avoids this): as written
        return "\n".join(r.strip() for r in rows)
    ncol = max(len(r) for r in parsed if r is not None)
    widths = [0] * ncol
    for r in parsed:
        for k, c in enumerate(r or ()):
            widths[k] = max(widths[k], len(c))
    lines = []
    for r in parsed:
        if r is None:
            lines.append("-+-".join("-" * w for w in widths))
        else:
            cells = list(r) + [""] * (ncol - len(r))
            lines.append(" | ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip())
    return "\n".join(lines)


# ---- inline -------------------------------------------------------------------------------------

_PH = re.compile(r"\x00(\d+)\x00")
_CODE = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
_BACKSLASH = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~|>])")
_MDLINK = re.compile(
    r"\[([^\[\]\n]+)\]\(\s*<?([^\s()<>\x00]+(?:\([^\s()<>\x00]*\)[^\s()<>\x00]*)*)>?(?:\s+\"[^\"\n]*\")?\s*\)"
)
_AUTOLINK = re.compile(r"<((?:https?|tg)://[^\s<>\"\x00]+|mailto:[^\s<>\"\x00]+)>")
_BAREURL = re.compile(r"(?:https?|tg)://[^\s<>\"\x00]+")
_URL_TRAIL = ".,;:!?)]}'\"*_~"

# Emphasis, applied to already-escaped text. '*' and '_' never open or close inside a word (2*3*4,
# snake_case, file_paths); '_' also needs a space or opening punctuation before it and a space or
# closing punctuation after it ('.' only at a sentence end), so __init__.py and my_var_ stay literal.
_US_BEFORE = r"(?<![^\s(\[{'\"\x00])"
_US_AFTER = r"(?=$|[\s,;:!?)\]}'\"\x00]|\.(?:\s|$))"
_BOLD_ITALIC = re.compile(r"(?<![\w*\\])\*\*\*(?=[^\s*])" + _SPAN + r"(?<=[^\s*\\])\*\*\*(?![\w*])")
_BOLD_STAR = re.compile(r"(?<!\\)\*\*(?=[^\s*])" + _SPAN + r"(?<=[^\s\\])\*\*")
_BOLD_US = re.compile(_US_BEFORE + r"__(?=[^\s_])" + _SPAN + r"(?<=[^\s_])__" + _US_AFTER)
_ITALIC_STAR = re.compile(r"(?<![\w*\\])\*(?=[^\s*])" + _SPAN + r"(?<=[^\s*\\])\*(?![\w*])")
_ITALIC_US = re.compile(_US_BEFORE + r"_(?=[^\s_])" + _SPAN + r"(?<=[^\s_])_" + _US_AFTER)
_STRIKE = re.compile(r"~~(?=\S)" + _SPAN + r"(?<=\S)~~")


def inline(s: str) -> str:
    store: list[str] = []
    out = _inline(s, store, links=True, emphasis=True)
    if not tags_balanced(_restore(out, store)):
        store = []
        out = _inline(s, store, links=True, emphasis=False)
    return _restore(out, store)


def _restore(s: str, store: list[str]) -> str:
    for _ in range(len(store) + 1):  # placeholders nest (a link label holding code): a few passes
        if "\x00" not in s:
            break
        s = _PH.sub(lambda m: store[int(m.group(1))], s)
    return s


def _inline(s: str, store: list[str], links: bool, emphasis: bool) -> str:
    def put(h: str) -> str:
        store.append(h)
        return f"\x00{len(store) - 1}\x00"

    def code(m: re.Match) -> str:
        body = m.group(2)
        if len(body) > 2 and body.startswith(" ") and body.endswith(" "):
            body = body[1:-1]
        return put(f"<code>{esc(body)}</code>")

    def link(m: re.Match) -> str:
        label = _inline(m.group(1), store, links=False, emphasis=emphasis)
        url = m.group(2)
        if "\x00" in url:  # defensive: a placeholder in a URL would put restored HTML in href
            return m.group(0)
        if url.lower().startswith(ALLOWED_SCHEMES):
            return put(f'<a href="{esc_attr(url)}">{label}</a>')
        return put(label)  # other schemes (javascript:, relative paths): the label as plain text

    def autolink(m: re.Match) -> str:
        url = m.group(1)
        return put(f'<a href="{esc_attr(url)}">{esc(url)}</a>')

    def bare(m: re.Match) -> str:
        url = m.group(0)
        cut = len(url.rstrip(_URL_TRAIL))
        if url[:cut].count("(") > url[:cut].count(")") and url[cut:].startswith(")"):
            cut += 1  # keep a closing paren that belongs to the URL (wikipedia style)
        return put(esc(url[:cut])) + url[cut:]  # Telegram links bare URLs by itself

    s = _CODE.sub(code, s)
    s = _BACKSLASH.sub(lambda m: put(esc(m.group(1))), s)
    if links:
        s = _MDLINK.sub(link, s)
        s = _AUTOLINK.sub(autolink, s)
    s = _BAREURL.sub(bare, s)
    s = esc(s)
    if emphasis:
        s = _BOLD_ITALIC.sub(r"<b><i>\1</i></b>", s)
        s = _BOLD_STAR.sub(r"<b>\1</b>", s)
        s = _BOLD_US.sub(r"<b>\1</b>", s)
        s = _ITALIC_STAR.sub(r"<i>\1</i>", s)
        s = _ITALIC_US.sub(r"<i>\1</i>", s)
        s = _STRIKE.sub(r"<s>\1</s>", s)
    return s


# ---- structure checks, splitting, plain fallback ------------------------------------------------

_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)[^<>]*>")
_TOKEN = re.compile(r"<[^<>]*>|&(?:#\d+|#[xX][0-9a-fA-F]+|[a-zA-Z]\w*);|[^<&]|[<&]")


def tags_balanced(h: str) -> bool:
    stack: list[str] = []
    for m in _TAG.finditer(h):
        if m.group(1):
            if not stack or stack.pop() != m.group(2).lower():
                return False
        else:
            stack.append(m.group(2).lower())
    return not stack


def _units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _token_units(t: str) -> int:
    if t.startswith("<") and len(t) > 1:
        return 0
    if t.startswith("&") and len(t) > 1:
        return _units(html.unescape(t))
    return _units(t)


def visible_len(h: str) -> int:
    """Length Telegram counts for this HTML: text after entity parsing, in UTF-16 units."""
    return sum(_token_units(t) for t in _TOKEN.findall(h))


def split_html(h: str, limit: int = SAFE_LIMIT) -> list[str]:
    """Cut HTML into chunks of at most `limit` visible UTF-16 units. Prefers a paragraph break,
    then a line break, then a space, in the second half of the chunk; else cuts between two
    characters. Never inside a tag or an entity. Tags open at a cut are closed at the end of the
    chunk and reopened (same attributes) at the start of the next."""
    if visible_len(h) <= limit:
        return [h]
    toks = _TOKEN.findall(h)
    out: list[str] = []
    start = 0
    stack: list[tuple[str, str]] = []  # (tag name, opening tag as written) open at `start`
    while start < len(toks):
        prefix = "".join(raw for _, raw in stack)
        st = list(stack)
        n = 0
        breaks: list[tuple[int, list, int, int]] = []  # (token index after break, stack, n, quality)
        cut = None
        i = start
        while i < len(toks):
            t = toks[i]
            m = _TAG.fullmatch(t)
            if m:
                if m.group(1):
                    if st and st[-1][0] == m.group(2).lower():
                        st.pop()
                else:
                    st.append((m.group(2).lower(), t))
                i += 1
                continue
            u = _token_units(t)
            if n + u > limit and n > 0:
                cut = _best_break(breaks, limit) or (i, list(st))
                break
            n += u
            i += 1
            if t == "\n":
                para = i - 2 >= start and toks[i - 2] == "\n"
                breaks.append((i, list(st), n, 2 if para else 1))
            elif t == " ":
                breaks.append((i, list(st), n, 0))
        if cut is None:
            out.append(prefix + "".join(toks[start:]))
            break
        idx, cst = cut
        body = "".join(toks[start:idx]).rstrip("\n")  # the break itself is not sent
        out.append(prefix + body + "".join(f"</{name}>" for name, _ in reversed(cst)))
        start, stack = idx, cst
        while start < len(toks) and toks[start] == "\n":
            start += 1  # the next chunk does not start with blank lines (spaces kept: code indent)
    return [c for c in out if visible_len(c) > 0]


def _best_break(breaks, limit):
    for quality in (2, 1, 0):
        for idx, st, n, q in reversed(breaks):
            if q == quality and n >= limit // 2:
                return idx, st
    return None


_A = re.compile(r'<a href="([^"]*)">(.*?)</a>', re.DOTALL)


def html_to_plain(h: str, limit: int | None = None) -> str:
    """Fallback text: tags removed, links as 'text (url)', entities decoded. The markdown symbols
    were already consumed by to_html, so none come back.

    With `limit` (UTF-16 units) the result always fits in ONE message: " (url)" is added only
    while it still fits, so a refused HTML chunk (visible length <= SAFE_LIMIT) maps to exactly
    one plain message and outbox progress (chunks_sent) stays exact on retries."""
    budget = [None if limit is None else limit - visible_len(h)]

    def a(m: re.Match) -> str:
        url = html.unescape(m.group(1))
        label = m.group(2)
        plain_label = html.unescape(re.sub(r"<[^<>]*>", "", label))
        if plain_label == url:
            return label
        extra = f" ({url})"
        if budget[0] is not None:
            if _units(extra) > budget[0]:
                return label  # no room left: the link text without its URL
            budget[0] -= _units(extra)
        return f"{label} ({esc(url)})"

    h = _A.sub(a, h)
    return html.unescape(re.sub(r"<[^<>]*>", "", h))


def is_parse_error(e: Exception) -> bool:
    """Telegram's 400 for HTML it cannot parse ("can't parse entities", "can't find end of the
    entity", "unsupported start tag")."""
    s = str(e).lower()
    return "parse" in s or "entit" in s


def render_chunks(text: str, limit: int = SAFE_LIMIT) -> list[str]:
    """What the gateway sends for one stored text: HTML chunks, each within Telegram's limit.
    Never empty and never a whitespace-only chunk (Telegram rejects "message text is empty"):
    such chunks (e.g. a lone empty code fence -> "<pre> </pre>") are dropped; if nothing is
    left, the raw text escaped, or EMPTY_REPLY when the raw text is blank too."""
    chunks = [c for c in split_html(to_html(text), limit) if html_to_plain(c).strip()]
    if chunks:
        return chunks
    raw = (text or "").replace("\x00", "").strip()
    return split_html(esc(raw), limit) if raw else [EMPTY_REPLY]


def split_plain(text: str, limit: int = SAFE_LIMIT) -> list[str]:
    """Plain-text split counting UTF-16 units (what Telegram counts): cut at the last line break
    in the second half of the chunk, else at the limit. Never returns an empty chunk."""
    chunks: list[str] = []
    while _units(text) > limit:
        end = _utf16_prefix(text, limit)
        cut = text.rfind("\n", 0, end)
        if cut < end // 2:
            cut = end
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return [c for c in chunks if c.strip()] or [EMPTY_REPLY]


def _utf16_prefix(text: str, limit: int) -> int:
    """Largest k such that text[:k] is at most `limit` UTF-16 units (at least 1 character)."""
    n = 0
    for k, ch in enumerate(text):
        n += 2 if ord(ch) > 0xFFFF else 1
        if n > limit:
            return max(k, 1)
    return len(text)
