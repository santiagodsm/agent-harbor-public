"""Raw mail headers for the mail actions (task 0103 X1; handoff 2026-10-29 section 5 item 2).

Worker side only (the coordinator never imports this module: it starts a child process and opens
network connections). Three parts:

1. Pure parsing (no I/O): `Authentication-Results` (RFC 8601), `DKIM-Signature` tags,
   `List-Unsubscribe` / `List-Unsubscribe-Post`, registrable domains and alignment. Folded header
   lines are unfolded first. `trusted_results` applies the trust rule of the unsubscribe safety
   rule: only the topmost header whose authserv-id is the account's provider (mx.google.com for
   Gmail; icloud.com and its hosts for iCloud, which writes one header per method:
   dkim-verifier.icloud.com, spf.icloud.com, dmarc.icloud.com). Reading from the top, the trusted
   block is the first run of provider headers, one per authserv-id; it ends at the first
   non-provider header or a repeated authserv-id (a sender can add its own lower copies, never
   one above the provider's). Anything missing or unparsable counts as fail.

2. `lookup(...)`: one message by Message-ID from the Mail store (the store reader's own helpers,
   connectors/mail_store.py, read-only, in a killable child with a timeout). It returns header
   facts only: the header block is split off the raw message and never decoded as a body;
   attachments are never opened; the body is never rendered. Only when asked
   (`want_html_link`, the browser fallback) the HTML part's SOURCE is scanned by a regex for one
   unsubscribe link. Plus the sender's history in the store (earlier messages from the address,
   or from the domain unless it is a free-mail or shared-sender domain, outside Junk/Spam/Trash) and whether
   The owner has written to the address.

3. `OneClickClient`: the RFC 8058 one-click POST. Plain `http.client` over TLS: https only, one
   POST with body `List-Unsubscribe=One-Click`, no cookies (nothing stores or sends them), no
   redirects (http.client never follows one: a 3xx is just the status), 10 s socket timeout,
   response body read up to 64 KB and discarded, only the status kept. Private, loopback and
   link-local targets are refused unless the caller allows them (tests only).
"""

from __future__ import annotations

import email.parser
import email.policy
import email.utils
import http.client
import ipaddress
import re
import socket
import sqlite3
import ssl
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.connectors._subproc import child_main, run_child

LOOKUP_TIMEOUT_S = 20.0
ONE_CLICK_BODY = b"List-Unsubscribe=One-Click"
ONE_CLICK_TIMEOUT_S = 10.0
MAX_RESPONSE_READ = 64 * 1024
MAX_HEADER_BYTES = 256 * 1024
MAX_HTML_SCAN = 512 * 1024

# Provider -> how its authserv-id looks. Gmail (and Google Workspace) writes ONE header with every
# method; iCloud writes one header per method under icloud.com hosts.
PROVIDERS = {
    "google": {"exact": ("mx.google.com",), "suffix": ()},
    "icloud": {"exact": ("icloud.com",), "suffix": (".icloud.com",)},
}
# Common second-level public suffixes (no public-suffix list in the standard library). A domain
# under one of these keeps three labels as its registrable domain.
_SECOND_LEVEL = frozenset(
    "co.uk org.uk ac.uk gov.uk com.mx org.mx gob.mx net.mx edu.mx com.au net.au org.au co.nz co.jp "
    "ne.jp or.jp com.br net.br org.br com.ar com.co com.pe com.es co.in co.za com.cn com.tw com.hk "
    "com.sg com.tr co.kr co.il".split()
)
# Free-mail domains: a domain match there says nothing about the sender (anyone can sign up), so
# history counts only the exact address for them.
FREEMAIL = frozenset(
    "gmail.com googlemail.com yahoo.com yahoo.com.mx ymail.com outlook.com hotmail.com live.com "
    "msn.com icloud.com me.com mac.com aol.com proton.me protonmail.com gmx.com gmx.net mail.com "
    "zoho.com yandex.com prodigy.net.mx".split()
)
# Shared-sender domains (task 0121): relay and masked-address services, where one domain carries
# mail from many unrelated senders. A domain match there says nothing about this sender (one
# relay address would pool the messages of every privaterelay.appleid.com sender), so
# history counts only the exact address, as for free-mail.
SHARED_SENDER = frozenset(
    "privaterelay.appleid.com mozmail.com relay.firefox.com duck.com simplelogin.com simplelogin.co "
    "slmail.me aleeas.com anonaddy.me anonaddy.com addy.io passmail.net passinbox.com "
    "reply.craigslist.org".split()
)


def address_only(domain: str | None) -> bool:
    """True when history must count the exact address, not the domain: free-mail or a shared-sender
    domain (the domain itself or any subdomain of a listed one)."""
    d = (domain or "").strip().lower().rstrip(".")
    if not d:
        return True
    if d in FREEMAIL or registrable(d) in FREEMAIL:
        return True
    return any(d == x or d.endswith("." + x) for x in SHARED_SENDER)


_JUNKISH = re.compile(
    r"(^|/)(junk|spam|bulk mail|trash|deleted messages|deleted items|\[gmail\]/(spam|trash))$", re.I
)
_SENT = re.compile(r"(^|/)(sent|sent messages|sent items|sent mail|\[gmail\]/sent mail)$", re.I)


# ---------------------------------------------------------------- pure parsing


def unfold(value: str) -> str:
    """RFC 5322 unfolding: CRLF/LF followed by white space is one space."""
    return re.sub(r"\r?\n[ \t]+", " ", value or "").replace("\r", "").replace("\n", " ").strip()


def _strip_comments(v: str) -> str:
    out, depth, quoted = [], 0, False
    for ch in v:
        if ch == '"' and depth == 0:
            quoted = not quoted
        if not quoted and ch == "(":
            depth += 1
            continue
        if not quoted and ch == ")" and depth:
            depth -= 1
            continue
        if depth == 0:
            out.append(ch)
    return "".join(out)


@dataclass(frozen=True)
class Method:
    name: str  # spf | dkim | dmarc | ...
    result: str  # pass | fail | softfail | neutral | none | temperror | permerror | policy ...
    props: dict = field(default_factory=dict)  # e.g. header.d, header.from, smtp.mailfrom, header.b


@dataclass(frozen=True)
class AuthResults:
    authserv_id: str
    methods: tuple[Method, ...]


_METHOD = re.compile(r"^([A-Za-z0-9_-]+)(?:/[0-9]+)?\s*=\s*([A-Za-z]+)(.*)$", re.S)
_PROP = re.compile(r"([A-Za-z]+\.[A-Za-z0-9_.-]+)\s*=\s*(\"[^\"]*\"|[^\s;]+)")


def parse_auth_results(value: str) -> AuthResults | None:
    """One Authentication-Results value -> AuthResults, or None when it cannot be read."""
    v = _strip_comments(unfold(value))
    parts = [p.strip() for p in v.split(";")]
    if not parts or not parts[0]:
        return None
    head = parts[0].split()
    servid = head[0].strip().lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", servid) or len(head) > 2:
        return None
    if len(head) == 2 and not head[1].isdigit():  # only an optional version number may follow
        return None
    methods = []
    for p in parts[1:]:
        if not p or p.lower() == "none":
            continue
        m = _METHOD.match(p)
        if not m:
            continue  # an unreadable method entry is simply absent (absent = fail)
        props = {k.lower(): val.strip('"') for k, val in _PROP.findall(m.group(3))}
        methods.append(Method(m.group(1).lower(), m.group(2).lower(), props))
    return AuthResults(servid, tuple(methods))


def serv_matches(servid: str, provider: str | None) -> bool:
    spec = PROVIDERS.get(provider or "")
    if not spec:
        return False
    s = (servid or "").lower()
    return s in spec["exact"] or any(s.endswith(x) for x in spec["suffix"])


def trusted_results(headers: list[tuple[str, str]], provider: str | None) -> dict[str, list[Method]]:
    """method -> its entries, from the trusted provider block only (see the module doc). Headers
    are in message order (topmost first). Unknown provider: nothing is trusted."""
    out: dict[str, list[Method]] = {}
    seen: set[str] = set()
    started = False
    for name, value in headers:
        if started and name.lower() == "received":
            # review r1 should-fix 5: the provider writes its results above its own Received line;
            # anything below that line came with the message and is never trusted
            break
        if name.lower() != "authentication-results":
            continue
        r = parse_auth_results(value)
        if r is None or not serv_matches(r.authserv_id, provider):
            if started:
                break
            continue
        if r.authserv_id in seen:
            break  # a second header with the same authserv-id is below the real one: not trusted
        started = True
        seen.add(r.authserv_id)
        by_name: dict[str, list[Method]] = {}
        for m in r.methods:
            by_name.setdefault(m.name, []).append(m)
        for k, ms in by_name.items():
            out.setdefault(k, ms)  # the topmost header that has the method wins
    return out


def parse_tags(value: str) -> dict[str, str]:
    """DKIM-Signature tag=value list (RFC 6376 3.2); white space inside values removed."""
    out = {}
    for part in unfold(value).split(";"):
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        out[k.strip().lower()] = re.sub(r"\s+", "", v)
    return out


def dkim_signatures(headers: list[tuple[str, str]]) -> list[dict]:
    """Every DKIM-Signature: d (lower case), the signed header names (lower case) and b."""
    sigs = []
    for name, value in headers:
        if name.lower() != "dkim-signature":
            continue
        t = parse_tags(value)
        signed = [h.strip().lower() for h in t.get("h", "").split(":") if h.strip()]
        sigs.append({"d": t.get("d", "").lower().rstrip("."), "h": signed, "b": t.get("b", "")})
    return sigs


def list_unsubscribe(value: str | None) -> tuple[list[str], list[str]]:
    """List-Unsubscribe (RFC 2369): (http(s) URLs, mailto URLs), in order."""
    urls, mailtos = [], []
    for u in re.findall(r"<\s*([^>]+?)\s*>", unfold(value or "")):
        u = re.sub(r"\s+", "", u)
        low = u.lower()
        if low.startswith("mailto:"):
            mailtos.append(u)
        elif low.startswith(("https://", "http://")):
            urls.append(u)
    return urls, mailtos


def is_one_click(value: str | None) -> bool:
    """List-Unsubscribe-Post: List-Unsubscribe=One-Click (RFC 8058 3.1)."""
    return re.sub(r"\s+", "", unfold(value or "")).lower() == "list-unsubscribe=one-click"


def registrable(domain: str | None) -> str:
    d = (domain or "").strip().lower().rstrip(".")
    labels = [x for x in d.split(".") if x]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def aligned(a: str | None, b: str | None) -> bool:
    """DMARC relaxed alignment: the same registrable domain."""
    ra, rb = registrable(a), registrable(b)
    return bool(ra) and ra == rb


def domain_of(addr: str | None) -> str:
    a = (addr or "").strip().lower()
    return a.rsplit("@", 1)[1].rstrip(".>") if "@" in a else a


_HREF = re.compile(
    r"<a\b[^>]*?href\s*=\s*([\"'])(https://[^\"'\s<>]{1,2000})\1[^>]*>(.{0,400}?)</a>", re.I | re.S
)


def html_unsubscribe_link(html: str) -> str | None:
    """The first https link whose text or URL says unsubscribe (code over the HTML source; never
    rendered). None when there is none."""
    for m in _HREF.finditer((html or "")[:MAX_HTML_SCAN]):
        url, text = m.group(2), re.sub(r"<[^>]+>", " ", m.group(3))
        if re.search(r"unsubscribe|opt[\s-]?out|darse de baja|cancelar suscripci", f"{text} {url}", re.I):
            return url
    return None


def split_headers(raw: bytes) -> list[tuple[str, str]]:
    """The header block of a raw RFC 822 message (up to the first empty line), in order, values
    kept raw (folded). The body is never parsed here."""
    m = re.search(rb"\r?\n\r?\n", raw[:MAX_HEADER_BYTES])
    block = raw[: m.start()] if m else raw[:MAX_HEADER_BYTES]
    msg = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(block + b"\n\n")
    return [(k, str(v)) for k, v in msg.items()]


def header_facts(headers: list[tuple[str, str]], provider: str | None) -> dict:
    """Everything the verdict and the unsubscribe rule need, from the headers alone."""
    first = {}
    for k, v in headers:
        first.setdefault(k.lower(), v)
    from_raw = unfold(first.get("from", ""))
    addrs = email.utils.getaddresses([from_raw]) if from_raw else []
    sender = (addrs[0][1] if addrs else "").strip().lower()
    froms = [k for k, _ in headers if k.lower() == "from"]
    trusted = trusted_results(headers, provider)

    def res(name):
        ms = trusted.get(name) or []
        return [{"result": m.result, **{k: v for k, v in m.props.items()}} for m in ms]

    lu_urls, lu_mailtos = list_unsubscribe(first.get("list-unsubscribe"))
    # review r1 should-fix 4: DKIM signs the bottom copy of a repeated header, we would read the top
    # one. More than one List-Unsubscribe or List-Unsubscribe-Post: never act on either.
    lu_n = sum(1 for k, _ in headers if k.lower() == "list-unsubscribe")
    lup_n = sum(1 for k, _ in headers if k.lower() == "list-unsubscribe-post")
    duplicated = lu_n > 1 or lup_n > 1
    return {
        "sender": sender,
        "sender_domain": domain_of(sender),
        "from_count": len(froms),
        "spf": res("spf"),
        "dkim": res("dkim"),
        "dmarc": res("dmarc"),
        "signatures": dkim_signatures(headers),
        "list_unsubscribe": {"urls": lu_urls, "mailtos": lu_mailtos},
        "list_unsubscribe_present": "list-unsubscribe" in first,
        "one_click": is_one_click(first.get("list-unsubscribe-post")) and not duplicated,
        "list_unsubscribe_duplicated": duplicated,
        "provider": provider,
        "trusted_methods": sorted(trusted),
    }


# ---------------------------------------------------------------- the store lookup (parent side)


class HeaderLookupError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def lookup(
    accounts,
    message_id: str,
    *,
    mail_root,
    owner_addresses=(),
    providers: dict | None = None,
    want_html_link: bool = False,
    timeout: float = LOOKUP_TIMEOUT_S,
) -> dict:
    """Header facts, history and placement of one message (any mailbox of an allowlisted account).
    Raises HeaderLookupError (code not_found / store / timeout)."""
    from agent_harbor.connectors._subproc import ConnectorError, ConnectorTimeout

    req = {
        "op": "lookup",
        "mail_root": str(mail_root),
        "accounts": sorted({a for a in accounts if a}),
        "message_id": bare_id(message_id),
        "owners": sorted({a.lower() for a in owner_addresses if a}),
        "providers": providers or {},
        "want_html_link": bool(want_html_link),
    }
    try:
        reply = run_child(__name__, req, timeout)
    except ConnectorTimeout:
        raise HeaderLookupError("timeout", "the Mail store did not answer in time") from None
    except ConnectorError as e:
        raise HeaderLookupError("store", str(e)[:200]) from None
    if not reply.get("ok"):
        raise HeaderLookupError(str(reply.get("error") or "store"), str(reply.get("detail") or "")[:200])
    return reply["result"]


def bare_id(message_id: str) -> str:
    """A Message-ID without angle brackets or white space (preview args forbid brackets)."""
    return re.sub(r"\s+", "", str(message_id or "")).strip("<>")


# ---------------------------------------------------------------- the child (touches the store)


def _lookup(req: dict) -> dict:
    from agent_harbor.connectors import mail_store as MS

    mail_root = Path(req["mail_root"])
    vdir, index = MS._store_paths(mail_root)
    accounts = set(req["accounts"])
    if not accounts:
        raise MS.MailStoreConfigError("empty allowlist")
    mid = req["message_id"]
    conn = MS._connect(index)
    try:
        conn.execute("BEGIN")
        MS.check_schema(conn)
        boxes: dict[int, tuple[str, str]] = {}
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            p = MS.parse_mailbox_url(url)
            if p and p[0] in accounts:
                boxes[rowid] = p
        if not boxes:
            raise MS.MailStoreConfigError("no mailboxes for the allowlisted accounts")
        marks = ",".join("?" * len(boxes))
        rows = conn.execute(
            "SELECT m.ROWID, m.mailbox, m.date_received, m.sender, a.address FROM messages m"
            " JOIN message_global_data g ON g.ROWID = m.global_message_id"
            " LEFT JOIN addresses a ON a.ROWID = m.sender"
            f" WHERE g.message_id_header IN (?, ?) AND m.deleted = 0 AND m.mailbox IN ({marks})"
            " ORDER BY m.ROWID DESC LIMIT 20",
            [mid, f"<{mid}>", *boxes],
        ).fetchall()
        if not rows:
            raise MS.MailStoreError("message not found", "not_found")
        rowid, box, received, sender_rowid, sender_addr = rows[0]
        account, mailbox = boxes[box]
        gmail = any(name.casefold().startswith("[gmail]") for a, name in boxes.values() if a == account)
        provider = (req.get("providers") or {}).get(account) or ("google" if gmail else "icloud")
        history = _history(conn, boxes, rowid, received, sender_addr or "", set(req.get("owners") or ()))
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise MS.MailStoreBusy(str(e)) from None
        raise MS.MailStoreFormatChanged(str(e)) from None
    finally:
        conn.close()
    files = MS.emlx_candidates(vdir, account, mailbox, rowid)
    if not files:
        raise MS.MailStoreError("the message file is not on disk (yet)", "no_file")
    raw = files[0].read_bytes()
    first, _, rest = raw.partition(b"\n")
    try:
        length = int(first.strip())
    except ValueError:
        raise MS.MailStoreFormatChanged("unexpected .emlx header") from None
    message = rest[:length]
    headers = split_headers(message)
    facts = header_facts(headers, provider)
    out = {
        "account": account,
        "mailbox": mailbox,
        "rowid": rowid,
        "date_received": received,
        "partial": files[0].name.endswith(".partial.emlx"),
        "facts": facts,
        "history": history,
        "html_link": None,
    }
    if req.get("want_html_link"):
        out["html_link"] = _html_link(message)
    return out


def _html_link(message: bytes) -> str | None:
    """The HTML part's source, decoded as text only (never rendered, no attachment opened)."""
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(message)
    for part in msg.walk():
        if part.get_content_type() != "text/html" or part.get_content_disposition() == "attachment":
            continue
        try:
            return html_unsubscribe_link(part.get_content())
        except (LookupError, ValueError):
            return None
    return None


def _history(conn, boxes, rowid: int, received, address: str, owners: set[str]) -> dict:
    """Earlier messages from the address (or its domain, unless free-mail or a shared-sender
    domain such as Apple's private relay), outside Junk/Spam/Trash, and whether the owner wrote to
    the address."""
    address = address.strip().lower()
    dom = domain_of(address)
    clean = [b for b, (_, name) in boxes.items() if not _JUNKISH.search(name)]
    if not address or not clean or received is None:
        return {"count": 0, "oldest": None, "wrote_to": False, "by": "address"}
    marks = ",".join("?" * len(clean))
    use_domain = not address_only(dom)
    reg = registrable(dom)
    cond = "lower(a.address) = ?"
    args: list = [address]
    if use_domain:
        cond = "(lower(a.address) = ? OR lower(a.address) LIKE ? OR lower(a.address) LIKE ?)"
        args += [f"%@{reg}", f"%.{reg}"]
    row = conn.execute(
        "SELECT COUNT(*), MIN(m.date_received) FROM messages m JOIN addresses a ON a.ROWID = m.sender"
        f" WHERE {cond} AND m.ROWID != ? AND m.deleted = 0 AND m.date_received < ?"
        f" AND m.mailbox IN ({marks})",
        [*args, rowid, received, *clean],
    ).fetchone()
    wrote = False
    have = {r[1] for r in conn.execute("PRAGMA table_info(recipients)")}
    if {"message", "address"} <= have and owners:
        om = ",".join("?" * len(owners))
        wrote = bool(
            conn.execute(
                "SELECT 1 FROM recipients r JOIN addresses ra ON ra.ROWID = r.address"
                " JOIN messages m ON m.ROWID = r.message JOIN addresses sa ON sa.ROWID = m.sender"
                f" WHERE lower(ra.address) = ? AND lower(sa.address) IN ({om}) LIMIT 1",
                [address, *sorted(owners)],
            ).fetchone()
        )
    return {
        "count": int(row[0] or 0),
        "oldest": row[1],
        "wrote_to": wrote,
        "by": "address or domain" if use_domain else "address",
    }


# ---------------------------------------------------------------- RFC 8058 one-click client


class RefusedURL(ValueError):
    """The URL is not one this client will POST to (the reason is the message)."""


class OneClickClient:
    """One POST, nothing else. `context`: the TLS context (default: system trust, hostname
    checked). `allow_private`: tests only (a local test server)."""

    def __init__(
        self,
        timeout: float = ONE_CLICK_TIMEOUT_S,
        context: ssl.SSLContext | None = None,
        allow_private: bool = False,
    ):
        self.timeout = float(timeout)
        self.context = context or ssl.create_default_context()
        self.allow_private = allow_private
        self.calls = 0

    def check(self, url: str) -> urllib.parse.SplitResult:
        try:
            u = urllib.parse.urlsplit(url)
        except ValueError:
            raise RefusedURL("unreadable URL") from None
        if u.scheme.lower() != "https":
            raise RefusedURL("only https is allowed")
        if u.username or u.password:
            raise RefusedURL("a URL with credentials is refused")
        if not u.hostname:
            raise RefusedURL("no host")
        return u

    def _public(self, host: str, port: int) -> None:
        if self.allow_private:
            return
        box: list = []

        def resolve():
            try:
                box.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            except OSError:
                box.append(None)

        t = threading.Thread(target=resolve, name="one-click-dns", daemon=True)
        t.start()
        t.join(self.timeout)  # the resolver has no timeout of its own
        infos = box[0] if box else None
        if not infos:
            raise RefusedURL("the host does not resolve")
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            # not is_global also covers 100.64.0.0/10 (shared address space, the Tailscale range)
            if (
                not ip.is_global
                or ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
            ):
                raise RefusedURL("the host is not a public address")

    def post(self, url: str) -> int:
        """The status code. Raises RefusedURL before any connection, OSError on a network error."""
        u = self.check(url)
        port = u.port or 443
        self._public(u.hostname, port)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        self.calls += 1
        conn = http.client.HTTPSConnection(u.hostname, port, timeout=self.timeout, context=self.context)
        try:
            conn.request(
                "POST",
                path,
                body=ONE_CLICK_BODY,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": "AgentHarbor-unsubscribe/1",
                },
            )
            resp = conn.getresponse()
            status = int(resp.status)
            resp.read(MAX_RESPONSE_READ)  # discarded: only the status is kept
            return status
        finally:
            conn.close()


if __name__ == "__main__":
    from agent_harbor.connectors import mail_store as _MS

    child_main({"lookup": _lookup}, errors=(_MS.MailStoreError,))
