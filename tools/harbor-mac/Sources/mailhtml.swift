// Formatted (HTML) email for harbor-mac 1.3.0 (Agent Harbor release 2 review, finding B1).
//
//   harbor-mac mail render-html --input -          {"body": md} -> {"html", "text"} (pure; preview / parity tests)
//   harbor-mac mail send-html --approval A [--check-only] --input -
//                                                  {"to","cc","bcc","subject","body","from","format":"html"}
//   harbor-mac mail check-smtp                     log in to iCloud SMTP and say NOOP (nothing is sent)
//   harbor-mac setup smtp [--password-stdin] [--account owner@icloud.example]
//                                                  (setup flag only; the installed copy only; run by the owner in
//                                                  Terminal: on a TTY it prompts with echo off)
//
// Why it lives here and not in Python: the SMTP credential (Keychain item agent-harbor-icloud-smtp)
// carries an access list with ONLY this binary (its ad-hoc CDHash), so no other process, Python or a
// session's `security` call included, can read it without a dialog. The password is
// a dedicated iCloud app-specific password ("Agent Harbor") that the owner types once in `setup smtp`;
// no other app's credential is read (release 2 review). The binary is signed with
// the hardened runtime (build.sh), so DYLD injection cannot borrow its Keychain access.
//
// What is approved and hashed is the Markdown SOURCE (same canonical object as Python's
// ask.mail_hash: action "mail.send_html", to, cc, bcc, subject, body, from, "format": "html"). What is
// sent is derived from it here, deterministically, by renderHTML / renderText: a line-by-line port of
// agent_harbor/mail_html.py (to_html / to_text). The two must give byte-identical output; the test
// suite feeds a corpus and a fuzz set through both. Change one, change the other in the same commit.
// Portability: the patterns use only explicit classes (no \s \w \d), whitespace in a line is space or
// tab, and string tests work on Unicode scalars (Swift's String == uses canonical equivalence, Python
// compares code points), so both sides read every input the same way. The body checks refuse the
// characters where Python `re` and ICU differ (controls, C1, U+2028/2029).
//
// Sending: one multipart/alternative message (text/plain then text/html, UTF-8, base64), From
// "Sam Rivera <owner@icloud.example>" (iCloud accepts only the account's own addresses), Bcc only
// in the envelope, plus owner@icloud.example always Bcc'd as a trace of every formatted send.
// Transport: /usr/bin/curl, smtp://smtp.mail.me.com:587 with --ssl-reqd (STARTTLS), 60 s for the
// whole command. The login goes to curl on a pipe (-K /dev/fd/3), never on the command line.

import CryptoKit
import Darwin
import Foundation
import Security

let HTML_ACTION = "mail.send_html"
let HTML_FROM_ADDRESS = "owner@icloud.example"
let TRACE_BCC = "owner@icloud.example"
let SMTP_ITEM = "agent-harbor-icloud-smtp"
let SMTP_URL = "smtp://smtp.mail.me.com:587"
let SMTP_TIMEOUT_S = 60.0
let CURL = "/usr/bin/curl"
let SMTP_COMMANDS: Set<String> = ["mail send-html", "mail check-smtp", "setup smtp"]

// MARK: - Scalar-exact string helpers (Python semantics)

typealias Scalars = [Unicode.Scalar]

func sc(_ s: String) -> Scalars { Array(s.unicodeScalars) }
func st(_ a: some Sequence<Unicode.Scalar>) -> String {
    var v = String.UnicodeScalarView()
    v.append(contentsOf: a)
    return String(v)
}
func same(_ a: String, _ b: String) -> Bool { a.unicodeScalars.elementsEqual(b.unicodeScalars) }
func startsS(_ s: String, _ p: String) -> Bool { s.unicodeScalars.starts(with: p.unicodeScalars) }
func endsS(_ s: String, _ p: String) -> Bool { sc(s).reversed().starts(with: sc(p).reversed()) }
func hasS(_ s: String, _ c: Unicode.Scalar) -> Bool { s.unicodeScalars.contains(c) }
func lenS(_ s: String) -> Int { s.unicodeScalars.count }
func dropS(_ s: String, _ n: Int) -> String { st(sc(s).dropFirst(n)) }
func isWS(_ u: Unicode.Scalar) -> Bool { u == " " || u == "\t" }
func stripSet(_ s: String, _ set: Set<Unicode.Scalar>, left: Bool = true, right: Bool = true) -> String {
    var a = sc(s)[...]
    while left, let f = a.first, set.contains(f) { a = a.dropFirst() }
    while right, let l = a.last, set.contains(l) { a = a.dropLast() }
    return st(a)
}
let WS_SET: Set<Unicode.Scalar> = [" ", "\t"]
func trimWS(_ s: String) -> String { stripSet(s, WS_SET) }
/// Python str.find for a scalar sequence; -1 if absent.
func findS(_ s: Scalars, _ p: Scalars, from: Int = 0) -> Int {
    guard !p.isEmpty, s.count >= p.count else { return p.isEmpty ? 0 : -1 }
    var i = from
    while i + p.count <= s.count {
        if s[i..<(i + p.count)].elementsEqual(p) { return i }
        i += 1
    }
    return -1
}
/// s.split(sep, 1)[0]
func beforeFirst(_ s: String, _ sep: Unicode.Scalar) -> String {
    let a = sc(s)
    if let i = a.firstIndex(of: sep) { return st(a[..<i]) }
    return s
}
/// s.rsplit(sep, 1)[-1]
func afterLast(_ s: String, _ sep: Unicode.Scalar) -> String {
    let a = sc(s)
    if let i = a.lastIndex(of: sep) { return st(a[(i + 1)...]) }
    return s
}
func asciiLower(_ s: String) -> String {
    st(s.unicodeScalars.map { ($0.value >= 65 && $0.value <= 90) ? Unicode.Scalar($0.value + 32)! : $0 })
}
/// Python str.split(sep) on a single scalar (keeps empty parts).
func splitS(_ s: String, _ sep: Unicode.Scalar) -> [String] {
    var out: [String] = []
    var cur = String.UnicodeScalarView()
    for u in s.unicodeScalars {
        if u == sep { out.append(String(cur)); cur = String.UnicodeScalarView() } else { cur.append(u) }
    }
    out.append(String(cur))
    return out
}

// MARK: - Regex (NSRegularExpression = ICU; same semantics as Python `re` for these patterns)

final class Rx {
    let re: NSRegularExpression
    init(_ pattern: String) { re = try! NSRegularExpression(pattern: pattern, options: []) }

    private func groups(_ m: NSTextCheckingResult, _ ns: NSString) -> [String?] {
        (0..<m.numberOfRanges).map { i in
            let r = m.range(at: i)
            return r.location == NSNotFound ? nil : ns.substring(with: r)
        }
    }
    /// re.match: the patterns start with ^ (no multiline), so the first match is anchored at 0.
    func match(_ s: String) -> [String?]? {
        let ns = s as NSString
        guard let m = re.firstMatch(in: s, options: [], range: NSRange(location: 0, length: ns.length)) else { return nil }
        return groups(m, ns)
    }
    func test(_ s: String) -> Bool { match(s) != nil }
    /// re.sub with a function.
    func sub(_ s: String, _ f: ([String?]) throws -> String) rethrows -> String {
        let ns = s as NSString
        var out = ""
        var last = 0
        for m in re.matches(in: s, options: [], range: NSRange(location: 0, length: ns.length)) {
            out += ns.substring(with: NSRange(location: last, length: m.range.location - last))
            out += try f(groups(m, ns))
            last = m.range.location + m.range.length
        }
        out += ns.substring(from: last)
        return out
    }
}

// The same patterns as agent_harbor/mail_html.py (ICU spelling: [ and { escaped inside sets).
let MD_WORD = "0-9A-Za-z_\\u00c0-\\u024f"
let RX_LINK = Rx("\\[([^\\]\\n]+)\\]\\(([^) \\t\\n]+)\\)")
let RX_CODE = Rx("`([^`\\n]+)`")
let RX_ESC = Rx("\\\\([!-/:-@\\[-`\\{-~])")
let RX_BOLD = Rx("\\*\\*(?=[^ \\t])(.+?)(?<=[^ \\t])\\*\\*|__(?=[^ \\t])(.+?)(?<=[^ \\t])__")
let RX_ITAL = Rx("(?<![\(MD_WORD)*])\\*(?=[^ \\t])([^*\\n]+?)(?<=[^ \\t])\\*(?![\(MD_WORD)*])"
    + "|(?<![\(MD_WORD)])_(?=[^ \\t])([^_\\n]+?)(?<=[^ \\t])_(?![\(MD_WORD)])")
let RX_HEADING = Rx("^(#{1,6})[ \\t]+(.*?)[ \\t]*#*[ \\t]*$")
let RX_UL = Rx("^[ \\t]*[-*+][ \\t]+(.*)$")
let RX_OL = Rx("^[ \\t]*([0-9]{1,3})[.)][ \\t]+(.*)$")
let RX_HR = Rx("^[ \\t]*(?:-[ \\t]*){3,}$|^[ \\t]*(?:\\*[ \\t]*){3,}$|^[ \\t]*(?:_[ \\t]*){3,}$")
let RX_TABLE_SEP = Rx("^[ \\t]*\\|?[ \\t]*:?-{3,}:?[ \\t]*(?:\\|[ \\t]*:?-{3,}:?[ \\t]*)*\\|?[ \\t]*$")
let RX_QUOTE = Rx("^[ \\t]*>[ \\t]?(.*)$")
let RX_HOLE = Rx("\\x00([0-9]+)\\x00")

let ST_BODY = "font-family:-apple-system,BlinkMacSystemFont,'Helvetica Neue',Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5;color:#1d1d1f;"
let ST_TABLE = "border-collapse:collapse;margin:8px 0;"
let ST_TH = "border:1px solid #c7c7cc;padding:4px 8px;background:#f2f2f7;text-align:left;"
let ST_TD = "border:1px solid #c7c7cc;padding:4px 8px;text-align:left;"
let ST_QUOTE = "margin:8px 0;padding-left:12px;border-left:3px solid #c7c7cc;color:#515154;"
let ST_CODE = "font-family:Menlo,Consolas,monospace;font-size:13px;background:#f2f2f7;padding:0 3px;"

struct MarkdownError: Error { let message: String }

/// html.escape(s, quote=...)
func esc(_ s: String, quote: Bool = false) -> String {
    var out = String.UnicodeScalarView()
    for u in s.unicodeScalars {
        switch u {
        case "&": out.append(contentsOf: "&amp;".unicodeScalars)
        case "<": out.append(contentsOf: "&lt;".unicodeScalars)
        case ">": out.append(contentsOf: "&gt;".unicodeScalars)
        case "\"" where quote: out.append(contentsOf: "&quot;".unicodeScalars)
        case "'" where quote: out.append(contentsOf: "&#x27;".unicodeScalars)
        default: out.append(u)
        }
    }
    return String(out)
}

func safeURL(_ url: String) -> Bool {
    let low = asciiLower(url)
    for p in ["https://", "http://", "mailto:"] where startsS(low, p) && lenS(url) > lenS(p) {
        let bad: Set<Unicode.Scalar> = [" ", "\t", "<", ">", "\"", "'", "(", ")", "\u{0}", "\n"]
        return !url.unicodeScalars.contains(where: { bad.contains($0) })
    }
    return false
}

// --- deceptive link text ---

let FILE_EXT: Set<String> = [
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "txt", "rtf", "jpg", "jpeg", "png",
    "gif", "heic", "webp", "svg", "md", "json", "xml", "html", "htm", "mp3", "mp4", "m4a", "wav",
    "key", "pages", "numbers", "py", "js", "ts", "sh", "ics", "vcf", "eml",
]
let LABEL_STRIP: Set<Unicode.Scalar> = Set("()[]<>\"'.,;:!?*_`".unicodeScalars)

func tldOK(_ t: String) -> Bool {
    (2...63).contains(lenS(t)) && t.unicodeScalars.allSatisfy { u in
        (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || u.value > 127
    }
}

func hostOfWord(_ word: String) -> String? {
    var rest = word
    var scheme = false
    let a = sc(rest)
    let i = findS(a, sc("://"))
    if i > 0 && a[..<i].allSatisfy({ u in u.isASCII && (isAlnumASCII(u) || u == "+" || u == "." || u == "-") }) {
        rest = st(a[(i + 3)...])
        scheme = true
    }
    for sep in ["/", "?", "#"] as [Unicode.Scalar] { rest = beforeFirst(rest, sep) }
    rest = afterLast(rest, "@")
    rest = beforeFirst(rest, ":")
    var host = stripSet(asciiLower(rest), ["."], left: false)
    if startsS(host, "www.") { host = dropS(host, 4) }
    if scheme { return host.unicodeScalars.isEmpty ? nil : host }
    let parts = splitS(host, ".")
    if parts.count < 2 || parts.contains(where: { $0.unicodeScalars.isEmpty }) || !tldOK(parts.last!) { return nil }
    if parts.count == 2 && FILE_EXT.contains(where: { same($0, parts.last!) }) { return nil }
    return host
}

func isAlnumASCII(_ u: Unicode.Scalar) -> Bool {
    (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || (u >= "0" && u <= "9")
}

func hrefHost(_ url: String) -> String {
    if startsS(asciiLower(url), "mailto:") {
        let addr = beforeFirst(dropS(url, 7), "?")
        return stripSet(asciiLower(afterLast(addr, "@")), ["."], left: false)
    }
    let a = sc(url)
    var rest = st(a[(findS(a, sc("://")) + 3)...])
    for sep in ["/", "?", "#"] as [Unicode.Scalar] { rest = beforeFirst(rest, sep) }
    rest = beforeFirst(afterLast(rest, "@"), ":")
    let host = stripSet(asciiLower(rest), ["."], left: false)
    return startsS(host, "www.") ? dropS(host, 4) : host
}

func checkLinkText(_ label: String, _ url: String) throws {
    let target = hrefHost(url)
    let mailto = startsS(asciiLower(url), "mailto:")
    var words: [String] = []
    var cur = String.UnicodeScalarView()
    for u in label.unicodeScalars {
        if isWS(u) { words.append(String(cur)); cur = String.UnicodeScalarView() } else { cur.append(u) }
    }
    words.append(String(cur))
    for raw in words {
        let word = stripSet(raw, LABEL_STRIP)
        if word.unicodeScalars.isEmpty { continue }
        let at = word.unicodeScalars.filter { $0 == "@" }.count
        if at == 1 && findS(sc(word), sc("://")) < 0 && !hasS(word, "/") {
            let parts = splitS(word, "@")
            let dhost = parts[0].unicodeScalars.isEmpty ? nil : hostOfWord(parts[1])
            if dhost == nil { continue }
            let addr = mailto ? asciiLower(beforeFirst(dropS(url, 7), "?")) : ""
            if !mailto || !same(addr, asciiLower(word)) {
                throw MarkdownError(message: "the link text \(word) looks like an email address but the link goes elsewhere")
            }
            continue
        }
        guard let host = hostOfWord(word) else { continue }
        if !(same(target, host) || endsS(target, "." + host)) {
            throw MarkdownError(message: "the link text \(word) looks like a web address but the link goes to \(target)")
        }
    }
}

// --- inline ---

final class Holes {
    var html: [String] = []
    var raw: [String] = []
    func put(_ converted: String, _ rawText: String) -> String {
        html.append(converted)
        raw.append(rawText)
        return "\u{0}\(html.count - 1)\u{0}"
    }
    func fill(_ s0: String, raw useRaw: Bool = false) -> String {
        var s = s0
        for _ in 0..<4 {
            if !hasS(s, "\u{0}") { break }
            let src = useRaw ? raw : html
            s = RX_HOLE.sub(s) { g in src[Int(g[1]!)!] }
        }
        return s
    }
}

func emphasis(_ s: String) -> String {
    let b = RX_BOLD.sub(s) { g in "<strong>" + (g[1] ?? g[2] ?? "") + "</strong>" }
    return RX_ITAL.sub(b) { g in "<em>" + (g[1] ?? g[2] ?? "") + "</em>" }
}

func removeNUL(_ s: String) -> String { st(s.unicodeScalars.filter { $0.value != 0 }) }

func inlineHTML(_ text0: String) throws -> String {
    let h = Holes()
    var text = removeNUL(text0)
    text = RX_CODE.sub(text) { g in h.put("<code style=\"\(ST_CODE)\">\(esc(g[1]!))</code>", g[1]!) }
    text = RX_ESC.sub(text) { g in h.put(esc(g[1]!), g[1]!) }
    text = try RX_LINK.sub(text) { g in
        let label = g[1]!, url = g[2]!
        if !safeURL(url) { return g[0]! }
        try checkLinkText(h.fill(label, raw: true), url)
        let inner = h.fill(emphasis(esc(label)))
        return h.put("<a href=\"\(esc(url, quote: true))\">\(inner)</a>", h.fill(label, raw: true))
    }
    return h.fill(emphasis(esc(text)))
}

func inlineText(_ text0: String) -> String {
    let h = Holes()
    var text = removeNUL(text0)
    text = RX_CODE.sub(text) { g in h.put(g[1]!, g[1]!) }
    text = RX_ESC.sub(text) { g in h.put(g[1]!, g[1]!) }
    text = RX_LINK.sub(text) { g in
        let label = g[1]!, url = g[2]!
        let shown = h.fill(label, raw: true)
        let bare = startsS(asciiLower(url), "mailto:") ? dropS(url, 7) : url
        let t = trimWS(shown)
        if same(t, url) || same(t, bare) { return h.put(shown, shown) }
        return h.put("\(shown) (\(bare))", shown)
    }
    text = RX_BOLD.sub(text) { g in g[1] ?? g[2] ?? "" }
    text = RX_ITAL.sub(text) { g in g[1] ?? g[2] ?? "" }
    return h.fill(text)
}

// --- blocks ---

func mdCells(_ line: String) -> [String] {
    var s = trimWS(line)
    if startsS(s, "|") { s = dropS(s, 1) }
    if endsS(s, "|") && !endsS(s, "\\|") { s = st(sc(s).dropLast()) }
    var cells: [String] = []
    var cur = String.UnicodeScalarView()
    let a = sc(s)
    var i = 0
    while i < a.count {
        let c = a[i]
        if c == "\\" && i + 1 < a.count && a[i + 1] == "|" {
            cur.append("\\"); cur.append("|")
            i += 2
            continue
        }
        if c == "|" { cells.append(String(cur)); cur = String.UnicodeScalarView() } else { cur.append(c) }
        i += 1
    }
    cells.append(String(cur))
    return cells.map(trimWS)
}

func mdLines(_ src: String) -> [String] {
    // \r\n -> \n, then \r -> \n, then split on \n (by scalars)
    var v = String.UnicodeScalarView()
    let a = sc(src)
    var i = 0
    while i < a.count {
        if a[i] == "\r" {
            v.append("\n")
            if i + 1 < a.count && a[i + 1] == "\n" { i += 1 }
        } else { v.append(a[i]) }
        i += 1
    }
    return splitS(String(v), "\n")
}

func isTableStart(_ lines: [String], _ i: Int) -> Bool {
    hasS(lines[i], "|") && i + 1 < lines.count && RX_TABLE_SEP.test(lines[i + 1])
}

enum MDBlock {
    case heading(Int, String), hr, ul([String]), ol([(Int, String)]), table([String], [[String]])
    case quote([String]), para([String])
}

func mdBlocks(_ src: String) -> [MDBlock] {
    let lines = mdLines(src)
    let n = lines.count
    var i = 0
    var out: [MDBlock] = []
    func blank(_ s: String) -> Bool { trimWS(s).unicodeScalars.isEmpty }
    func continuation(_ j: Int) -> Bool {
        j < n && (startsS(lines[j], "  ") || startsS(lines[j], "\t")) && !blank(lines[j])
            && !RX_UL.test(lines[j]) && !RX_OL.test(lines[j])
    }
    while i < n {
        let line = lines[i]
        if blank(line) { i += 1; continue }
        if let m = RX_HEADING.match(line) {
            out.append(.heading(lenS(m[1]!), m[2]!))
            i += 1
            continue
        }
        if RX_HR.test(line) { out.append(.hr); i += 1; continue }
        if isTableStart(lines, i) {
            let header = mdCells(line)
            var rows: [[String]] = []
            i += 2
            while i < n && !blank(lines[i]) && hasS(lines[i], "|") { rows.append(mdCells(lines[i])); i += 1 }
            out.append(.table(header, rows))
            continue
        }
        if RX_UL.test(line) {
            var items: [String] = []
            while i < n, let m = RX_UL.match(lines[i]) {
                items.append(m[1]!)
                i += 1
                while continuation(i) { items[items.count - 1] += "\n" + trimWS(lines[i]); i += 1 }
            }
            out.append(.ul(items))
            continue
        }
        if RX_OL.test(line) {
            var items: [(Int, String)] = []
            while i < n, let m = RX_OL.match(lines[i]) {
                items.append((Int(m[1]!)!, m[2]!))
                i += 1
                while continuation(i) { items[items.count - 1].1 += "\n" + trimWS(lines[i]); i += 1 }
            }
            out.append(.ol(items))
            continue
        }
        if RX_QUOTE.test(line) {
            var q: [String] = []
            while i < n, let m = RX_QUOTE.match(lines[i]) { q.append(m[1]!); i += 1 }
            out.append(.quote(q))
            continue
        }
        var para: [String] = []
        while i < n && !blank(lines[i])
            && !(RX_HEADING.test(lines[i]) || RX_HR.test(lines[i]) || RX_UL.test(lines[i]) || RX_OL.test(lines[i])
                 || RX_QUOTE.test(lines[i]) || isTableStart(lines, i)) {
            para.append(lines[i])
            i += 1
        }
        out.append(.para(para))
    }
    return out
}

func multiHTML(_ text: String) throws -> String { try splitS(text, "\n").map(inlineHTML).joined(separator: "<br>") }

func renderHTML(_ src: String) throws -> String {
    var out: [String] = []
    for b in mdBlocks(src) {
        switch b {
        case let .heading(level, text): out.append("<h\(level)>\(try inlineHTML(text))</h\(level)>")
        case .hr: out.append("<hr style=\"border:none;border-top:1px solid #c7c7cc;\">")
        case let .ul(items): out.append("<ul>" + (try items.map { "<li>\(try multiHTML($0))</li>" }.joined()) + "</ul>")
        case let .ol(items):
            out.append("<ol>" + (try items.map { "<li value=\"\($0.0)\">\(try multiHTML($0.1))</li>" }.joined()) + "</ol>")
        case let .table(header, rows):
            let width = header.count
            for r in rows where r.count > width {
                throw MarkdownError(message: "a table row has \(r.count) cells but the header has \(width)")
            }
            let th = try header.map { "<th style=\"\(ST_TH)\">\(try inlineHTML($0))</th>" }.joined()
            let body = try rows.map { r in
                "<tr>" + (try (r + Array(repeating: "", count: width - r.count)).map {
                    "<td style=\"\(ST_TD)\">\(try inlineHTML($0))</td>"
                }.joined()) + "</tr>"
            }.joined()
            out.append("<table style=\"\(ST_TABLE)\"><thead><tr>\(th)</tr></thead><tbody>\(body)</tbody></table>")
        case let .quote(lines):
            out.append("<blockquote style=\"\(ST_QUOTE)\">" + (try lines.map(inlineHTML).joined(separator: "<br>")) + "</blockquote>")
        case let .para(lines):
            out.append("<p>" + (try lines.map(inlineHTML).joined(separator: "<br>")) + "</p>")
        }
    }
    return "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"></head><body style=\"\(ST_BODY)\">\n"
        + out.joined(separator: "\n") + "\n</body></html>\n"
}

func renderText(_ src: String) -> String {
    var out: [String] = []
    for line0 in mdLines(src) {
        var line = line0
        if let m = RX_HEADING.match(line) {
            line = m[2]!
        } else if RX_TABLE_SEP.test(line) && hasS(line, "-") {
            continue
        }
        out.append(stripSet(inlineText(line), WS_SET, left: false))
    }
    return stripSet(out.joined(separator: "\n"), ["\n"]) + "\n"
}

// MARK: - The formatted-mail payload (same canonical object as Python's ask.mail_hash)

/// Characters where Python `re` and ICU read a line differently, and invisible/bidi characters
/// (ask._HTML_BODY_BAD and ask._INVISIBLE, release 2 review).
func htmlTextProblem(_ s: String, body: Bool) -> String? {
    for u in s.unicodeScalars {
        let v = u.value
        if body && (v == 0x09 || v == 0x0A || v == 0x0D) { continue }
        if v < 0x20 || (0x7F...0x9F).contains(v) || v == 0x2028 || v == 0x2029 { return "control characters" }
        if v == 0xAD || v == 0x180E || (0x200B...0x200F).contains(v) || (0x202A...0x202E).contains(v)
            || (0x2060...0x2064).contains(v) || (0x2066...0x2069).contains(v) || v == 0xFEFF
            || (0xE0000...0xE007F).contains(v) {
            return "invisible or bidi formatting characters"
        }
    }
    return nil
}

func htmlPayload(_ p: [String: Any]) throws -> MailPayload {
    let m = try mailPayload(p, requireTo: true)
    guard (p["format"] as? String) == "html" else { throw usage("send-html needs \"format\": \"html\"") }
    let addr: String = {
        if isEmail(m.from) { return m.from }
        guard let open = m.from.range(of: " <", options: .backwards) else { return "" }
        return String(m.from[open.upperBound..<m.from.index(before: m.from.endIndex)])
    }()
    guard same(addr, HTML_FROM_ADDRESS) else {
        throw refused("sender_not_allowed", ["message": "formatted email goes out only as \(HTML_FROM_ADDRESS)"])
    }
    if let why = htmlTextProblem(m.subject, body: false) { throw usage("subject has \(why)") }
    if let why = htmlTextProblem(m.body, body: true) { throw usage("body has \(why)") }
    if m.body.unicodeScalars.allSatisfy({ isWS($0) || $0 == "\n" || $0 == "\r" }) { throw usage("body is empty") }
    return m
}

func htmlPayloadHash(_ m: MailPayload) -> String {
    var o = m.canonicalObject
    o["action"] = HTML_ACTION
    o["format"] = "html"
    return sha256Hex(canonicalJSON(o))
}

func renderChecked(_ body: String) throws -> (html: String, text: String) {
    do {
        return (try renderHTML(body), renderText(body))
    } catch let e as MarkdownError {
        throw refused("markdown_refused", ["message": e.message])
    }
}

// MARK: - Processes (curl, security, op): argv only, pipes for everything secret

struct ProcResult { var status: Int32; var out: Data; var err: Data }

/// Runs `path` with `args` and a minimal environment. `stdin` goes to fd 0, `fd3` (if any) to fd 3
/// (curl reads its login there with -K /dev/fd/3). Bounded by the command's watchdog.
func runProcess(_ path: String, _ args: [String], env: [String: String], stdin: Data? = nil, fd3: Data? = nil) throws -> ProcResult {
    var actions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&actions)
    defer { posix_spawn_file_actions_destroy(&actions) }
    var pin: [Int32] = [-1, -1], pout: [Int32] = [-1, -1], perr: [Int32] = [-1, -1], p3: [Int32] = [-1, -1]
    guard pipe(&pin) == 0, pipe(&pout) == 0, pipe(&perr) == 0, pipe(&p3) == 0 else {
        throw Fail(code: .failed, error: "pipe_failed")
    }
    posix_spawn_file_actions_adddup2(&actions, pin[0], 0)
    posix_spawn_file_actions_adddup2(&actions, pout[1], 1)
    posix_spawn_file_actions_adddup2(&actions, perr[1], 2)
    posix_spawn_file_actions_adddup2(&actions, p3[0], 3)
    // Only fds 0-3 reach the child (CLOEXEC_DEFAULT closes every other inherited fd, our own pipe
    // ends included, so curl sees EOF on stdin when the message has been written).
    var attr: posix_spawnattr_t?
    posix_spawnattr_init(&attr)
    defer { posix_spawnattr_destroy(&attr) }
    posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT))
    signal(SIGPIPE, SIG_IGN)  // a child that exits early must not kill us mid-write
    let argv: [UnsafeMutablePointer<CChar>?] = ([path] + args).map { strdup($0) } + [nil]
    let envp: [UnsafeMutablePointer<CChar>?] = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
    defer { argv.forEach { free($0) }; envp.forEach { free($0) } }
    var pid: pid_t = 0
    let rc = posix_spawn(&pid, path, &actions, &attr, argv, envp)
    if rc == 0 { childPid = pid }  // the watchdog kills it on timeout (review S4)
    close(pin[0]); close(pout[1]); close(perr[1]); close(p3[0])
    guard rc == 0 else {
        close(pin[1]); close(pout[0]); close(perr[0]); close(p3[1])
        throw Fail(code: .notAuthorized, error: "not_set_up", detail: ["message": "\(path) cannot be started (errno \(rc))"])
    }
    let win = pin[1], w3 = p3[1]
    Thread { if let d = stdin { writeAll(win, d) }; close(win) }.start()
    Thread { if let d = fd3 { writeAll(w3, d) }; close(w3) }.start()
    var errData = Data()
    let errDone = DispatchSemaphore(value: 0)
    let rerr = perr[0]
    Thread {
        errData = FileHandle(fileDescriptor: rerr, closeOnDealloc: true).readDataToEndOfFile()
        errDone.signal()
    }.start()
    let outData = FileHandle(fileDescriptor: pout[0], closeOnDealloc: true).readDataToEndOfFile()
    errDone.wait()
    var status: Int32 = 0
    while waitpid(pid, &status, 0) == -1 && errno == EINTR {}
    childPid = 0
    let code: Int32 = (status & 0x7F) == 0 ? (status >> 8) & 0xFF : 128 + (status & 0x7F)
    return ProcResult(status: code, out: outData, err: errData)
}

// MARK: - The SMTP credential (Keychain item readable only by this binary)

struct SMTPLogin { var account: String; var password: String }

/// Reads agent-harbor-icloud-smtp without ever showing a dialog. A rebuilt helper has a new CDHash,
/// which the item's access list does not name: the read then fails (errSecAuthFailed) instead of
/// prompting, and the answer is "run harbor-mac setup smtp in a setup session".
func readSMTPLogin() throws -> SMTPLogin {
    #if HARBOR_MAC_TESTING
        if let pw = testEnv("HARBOR_MAC_SMTP_TEST_PASSWORD") {
            return SMTPLogin(account: testEnv("HARBOR_MAC_SMTP_TEST_ACCOUNT") ?? HTML_FROM_ADDRESS, password: pw)
        }
    #endif
    gate("keychain")
    SecKeychainSetUserInteractionAllowed(false)
    let q: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: SMTP_ITEM,
        kSecAttrAccount as String: HTML_FROM_ADDRESS,  // the one account (review M2)
        kSecReturnData as String: true,
        kSecReturnAttributes as String: true,
        kSecMatchLimit as String: kSecMatchLimitOne,
        kSecUseAuthenticationUI as String: kSecUseAuthenticationUIFail,  // never a dialog (review M1)
    ]
    var out: CFTypeRef?
    let s = SecItemCopyMatching(q as CFDictionary, &out)
    switch s {
    case errSecSuccess:
        guard let d = out as? [String: Any], let data = d[kSecValueData as String] as? Data,
              let pw = String(data: data, encoding: .utf8), !pw.isEmpty else {
            throw Fail(code: .failed, error: "smtp_credential_unreadable")
        }
        let acct = d[kSecAttrAccount as String] as? String ?? HTML_FROM_ADDRESS
        return SMTPLogin(account: acct, password: pw)
    case errSecItemNotFound:
        throw Fail(code: .notAuthorized, error: "smtp_not_set_up",
                   detail: ["message": "no Keychain item \(SMTP_ITEM); run `harbor-mac setup smtp` in a setup session"])
    case errSecAuthFailed, errSecInteractionNotAllowed:
        throw Fail(code: .notAuthorized, error: "smtp_credential_locked",
                   detail: ["message": "the Keychain item \(SMTP_ITEM) does not trust this helper build (rebuilt helper?); run `harbor-mac setup smtp` in a setup session",
                            "status": Int(s)])
    default:
        throw Fail(code: .failed, error: "keychain_error", detail: ["status": Int(s)])
    }
}

/// For `status`: ready | not_set_up | locked | error. Reads the item (interaction off), keeps nothing.
func smtpStatus() -> String {
    do {
        _ = try readSMTPLogin()
        return "ready"
    } catch let f as Fail {
        return f.error == "smtp_not_set_up" ? "not_set_up" : f.error == "smtp_credential_locked" ? "locked" : "error"
    } catch { return "error" }
}

/// Stores the credential with an access list naming only this binary. Setup session only: the
/// delete of an older item (whose list names an older build) may show a dialog; the owner answers it.
func storeSMTPLogin(_ login: SMTPLogin) throws {
    gate("keychain")
    let del: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: SMTP_ITEM]  // any account
    let ds = SecItemDelete(del as CFDictionary)
    guard ds == errSecSuccess || ds == errSecItemNotFound else {
        throw Fail(code: .failed, error: "keychain_delete_failed", detail: ["status": Int(ds)])
    }
    var me: SecTrustedApplication?
    var s = SecTrustedApplicationCreateFromPath(nil, &me)  // nil = this binary (its code requirement)
    guard s == errSecSuccess, let app = me else { throw Fail(code: .failed, error: "keychain_acl_failed", detail: ["status": Int(s)]) }
    var access: SecAccess?
    s = SecAccessCreate(SMTP_ITEM as CFString, [app] as CFArray, &access)
    guard s == errSecSuccess, let acc = access else { throw Fail(code: .failed, error: "keychain_acl_failed", detail: ["status": Int(s)]) }
    let add: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: SMTP_ITEM,
        kSecAttrAccount as String: login.account,
        kSecAttrLabel as String: SMTP_ITEM,
        kSecAttrDescription as String: "Agent Harbor: iCloud SMTP app-specific password (harbor-mac only)",
        kSecValueData as String: Data(login.password.utf8),
        kSecAttrAccess as String: acc,
    ]
    s = SecItemAdd(add as CFDictionary, nil)
    guard s == errSecSuccess else { throw Fail(code: .failed, error: "keychain_add_failed", detail: ["status": Int(s)]) }
}

/// The password, typed by the owner: on a TTY a prompt with echo off (readpassphrase), else the first
/// line of stdin (`--password-stdin`, for a pipe). Never echoed, never printed.
func readPassword(_ p: [String: Any]) throws -> String {
    if isatty(0) == 1 {
        var buf = [CChar](repeating: 0, count: 512)
        guard readpassphrase("iCloud app-specific password for \(HTML_FROM_ADDRESS) (typing is hidden): ",
                             &buf, buf.count, RPP_ECHO_OFF | RPP_REQUIRE_TTY) != nil else {
            throw usage("no password read")
        }
        defer { for i in buf.indices { buf[i] = 0 } }
        return String(cString: buf)
    }
    guard p["password-stdin"] as? Bool ?? false else {
        throw usage("run it in Terminal (it prompts), or pipe the password with --password-stdin")
    }
    let data = FileHandle.standardInput.readData(ofLength: 4097)
    guard data.count <= 4096 else { throw usage("the password is too long") }
    return (String(data: data, encoding: .utf8) ?? "").split(separator: "\n", omittingEmptySubsequences: false)
        .first.map(String.init)?.trimmingCharacters(in: CharacterSet(charactersIn: "\r")) ?? ""
}

// MARK: - The message (RFC 5322 + MIME, built here from the approved payload)

func b64Lines(_ d: Data) -> String {
    let s = d.base64EncodedString()
    var out: [String] = []
    var i = s.startIndex
    while i < s.endIndex {
        let j = s.index(i, offsetBy: 76, limitedBy: s.endIndex) ?? s.endIndex
        out.append(String(s[i..<j]))
        i = j
    }
    return out.joined(separator: "\r\n")
}

/// A header value: as is when printable ASCII, else RFC 2047 encoded words (UTF-8, base64), each
/// at most 45 bytes of text, never splitting a character.
func headerText(_ s: String) -> String {
    if s.unicodeScalars.allSatisfy({ $0.value >= 0x20 && $0.value < 0x7F }) && !s.contains("=?") { return s }
    var words: [String] = []
    var chunk = Data()
    for u in s.unicodeScalars {
        let b = Data(String(u).utf8)
        if chunk.count + b.count > 45 { words.append("=?utf-8?b?\(chunk.base64EncodedString())?="); chunk = Data() }
        chunk.append(b)
    }
    if !chunk.isEmpty { words.append("=?utf-8?b?\(chunk.base64EncodedString())?=") }
    return words.joined(separator: "\r\n ")
}

func fromHeader(_ from: String) -> (header: String, address: String) {
    if isEmail(from) { return ("\"Sam Rivera\" <\(from)>", from) }
    let open = from.range(of: " <", options: .backwards)!
    let name = String(from[from.startIndex..<open.lowerBound])
    let addr = String(from[open.upperBound..<from.index(before: from.endIndex)])
    let shown = name.unicodeScalars.allSatisfy({ $0.isASCII })
        ? "\"" + name.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"") + "\""
        : headerText(name)
    return ("\(shown) <\(addr)>", addr)
}

func buildMessage(_ m: MailPayload, html: String, text: String) -> (data: Data, messageID: String, from: String) {
    let (from, addr) = fromHeader(m.from)
    let df = DateFormatter()
    df.locale = Locale(identifier: "en_US_POSIX")
    df.dateFormat = "EEE, dd MMM yyyy HH:mm:ss Z"
    let domain = afterLast(addr, "@")
    let mid = "<\(UUID().uuidString.lowercased())@\(domain)>"
    let boundary = "=_harbor_" + UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    var h = [
        "From: \(from)",
        "To: \(m.to.joined(separator: ", "))",
    ]
    if !m.cc.isEmpty { h.append("Cc: \(m.cc.joined(separator: ", "))") }
    h += [
        "Subject: \(headerText(m.subject))",
        "Date: \(df.string(from: Date()))",
        "Message-ID: \(mid)",
        "MIME-Version: 1.0",
        "Content-Type: multipart/alternative; boundary=\"\(boundary)\"",
    ]
    func crlf(_ s: String) -> String { mdLines(s).joined(separator: "\r\n") }
    let parts = [
        "--\(boundary)", "Content-Type: text/plain; charset=\"utf-8\"", "Content-Transfer-Encoding: base64", "",
        b64Lines(Data(crlf(text).utf8)),
        "--\(boundary)", "Content-Type: text/html; charset=\"utf-8\"", "Content-Transfer-Encoding: base64", "",
        b64Lines(Data(crlf(html).utf8)),
        "--\(boundary)--", "",
    ]
    let all = h.joined(separator: "\r\n") + "\r\n\r\n" + parts.joined(separator: "\r\n")
    return (Data(all.utf8), mid, from)
}

/// Envelope recipients: To, Cc, Bcc and the trace copy, each address once (ASCII case ignored).
func envelope(_ m: MailPayload) -> [String] {
    var seen: Set<String> = []
    var out: [String] = []
    for a in m.to + m.cc + m.bcc + [TRACE_BCC] where seen.insert(asciiLower(a)).inserted { out.append(a) }
    return out
}

// MARK: - curl

func curlConfig(_ login: SMTPLogin) -> Data {
    func q(_ s: String) -> String { s.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"") }
    return Data("user = \"\(q(login.account)):\(q(login.password))\"\n".utf8)
}

/// Fixed curl arguments for every SMTP call. Pure, so a test can pin them. "-q" must stay first (no
/// ~/.curlrc, review S2). Never put code after a `//` on the same line of this literal: it is swallowed
/// (1.3.0 shipped with --url / --ssl-reqd / --tlsv1.2 inside a comment).
func curlBaseArgs() -> [String] {
    return [
        "-q",  // first: no ~/.curlrc (review S2)
        "--silent", "--show-error",
        "--url", SMTP_URL, "--ssl-reqd", "--tlsv1.2",
        "--connect-timeout", "15", "--max-time", "50", "-K", "/dev/fd/3",
    ]
}

func runCurl(_ args: [String], login: SMTPLogin, stdin: Data?) throws {
    gate("smtp")
    let base = curlBaseArgs()
    #if HARBOR_MAC_TESTING
        // Test hook: record the exact curl argument list instead of running curl (never in production).
        if let dump = testEnv("HARBOR_MAC_CURL_ARGS_DUMP") {
            try? JSONSerialization.data(withJSONObject: base + args).write(to: URL(fileURLWithPath: dump))
            return
        }
    #endif
    let r = try runProcess(CURL, base + args, env: ["PATH": "/usr/bin:/bin"], stdin: stdin, fd3: curlConfig(login))
    let err = String(decoding: r.err.prefix(300), as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    switch r.status {
    case 0: return
    case 67: throw Fail(code: .notAuthorized, error: "smtp_login_refused", detail: ["message": "iCloud refused the app-specific password"])
    case 28: throw Fail(code: .timeout, error: "smtp_timeout")
    default: throw Fail(code: .failed, error: "smtp_failed", detail: ["curl_exit": Int(r.status), "message": err])
    }
}

// MARK: - Commands

func runSMTP(_ r: Request) throws -> Never {
    let p = r.params
    switch r.name {
    case "mail send-html":
        let id = p["approval"] as! String
        let m = try htmlPayload(p)
        let hash = htmlPayloadHash(m)
        let rendered = try renderChecked(m.body)
        try checkApproval(id, hash: hash, action: HTML_ACTION)  // again, in the process that sends
        let login = try readSMTPLogin()  // before burning: a missing credential does not waste the approval
        try consumeApproval(id, hash: hash)
        let msg = buildMessage(m, html: rendered.html, text: rendered.text)
        let rcpts = envelope(m)
        #if HARBOR_MAC_TESTING
            if let dump = testEnv("HARBOR_MAC_SMTP_TEST_DUMP") {
                let rec: [String: Any] = ["mail_from": HTML_FROM_ADDRESS, "rcpt": rcpts, "account": login.account,
                                          "message": String(decoding: msg.data, as: UTF8.self)]
                try? JSONSerialization.data(withJSONObject: rec).write(to: URL(fileURLWithPath: dump))
                emitOK(["sent": true, "approval": id, "payload_hash": hash, "message_id": msg.messageID, "from": msg.from,
                        "recipients": rcpts.count, "trace_bcc": TRACE_BCC, "via": SMTP_URL])
            }
        #endif
        do {
            try runCurl(["--mail-from", HTML_FROM_ADDRESS] + rcpts.flatMap { ["--mail-rcpt", $0] } + ["--upload-file", "-"],
                        login: login, stdin: msg.data)
        } catch var f as Fail {
            f.detail["approval"] = id
            f.detail["approval_consumed"] = true
            throw f
        }
        emitOK(["sent": true, "approval": id, "payload_hash": hash, "message_id": msg.messageID, "from": msg.from,
                "recipients": rcpts.count, "trace_bcc": TRACE_BCC, "via": SMTP_URL])
    case "mail check-smtp":
        let login = try readSMTPLogin()
        try runCurl(["-X", "NOOP"], login: login, stdin: nil)
        emitOK(["server": SMTP_URL, "login": "ok", "account": login.account])
    case "setup smtp":
        gate("password")
        let login = SMTPLogin(account: HTML_FROM_ADDRESS, password: try readPassword(p))
        guard (1...256).contains(login.password.unicodeScalars.count), !hasControl(login.password, allowNewlines: false) else {
            throw usage("the password must be 1-256 characters without control characters")
        }
        try storeSMTPLogin(login)
        let back = try readSMTPLogin()  // proves the access list lets this binary read it without a dialog
        guard back.password == login.password else { throw Fail(code: .failed, error: "keychain_readback_mismatch") }
        var out: [String: Any] = ["service": "smtp", "stored": true, "item": SMTP_ITEM, "account": login.account,
                                  "trusted_app": executablePath()]
        do {
            try runCurl(["-X", "NOOP"], login: login, stdin: nil)
            out["login"] = "ok"
        } catch let f as Fail {
            out["login"] = f.error
            out["login_detail"] = f.detail  // curl_exit / message only; curl's stderr never holds the password
        }
        emitOK(out)
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

/// Pure checks for the SMTP commands (run in validate(), before anything else).
func validateSMTP(_ r: Request) throws -> Bool {
    let p = r.params
    switch r.name {
    case "mail render-html":
        return false
    case "mail send-html":
        guard let id = p["approval"] as? String else { throw usage("--approval <id> is required") }
        guard isToken(id, max: 64) else { throw usage("--approval must be 1-64 of [A-Za-z0-9_-]") }
        let m = try htmlPayload(p)
        _ = try renderChecked(m.body)
        try checkApproval(id, hash: htmlPayloadHash(m), action: HTML_ACTION)
        return !(p["check-only"] as? Bool ?? false)
    case "mail check-smtp":
        return true
    case "setup smtp":
        try checkSetupFlag()
        // one account only: the item is read back by account (review M2)
        if let a = p["account"] as? String, !same(a, HTML_FROM_ADDRESS) {
            throw usage("--account can only be \(HTML_FROM_ADDRESS)")
        }
        #if !HARBOR_MAC_TESTING
            // the access list names the binary that runs this: it must be the installed helper
            let installed = appRoot() + "/libexec/harbor-mac"
            var buf = [CChar](repeating: 0, count: Int(PATH_MAX))
            let real = realpath(installed, &buf) != nil ? String(cString: buf) : installed
            guard executablePath() == real else {
                throw refused("not_the_installed_helper", ["message": "run \(installed) setup smtp (the installed copy)"])
            }
        #endif
        return true
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

func renderOnly(_ r: Request) throws -> Never {
    let body = r.params["body"] as? String ?? ""
    if let why = htmlTextProblem(body, body: true) { throw usage("body has \(why)") }
    let out = try renderChecked(body)
    emitOK(["html": out.html, "text": out.text])
}
