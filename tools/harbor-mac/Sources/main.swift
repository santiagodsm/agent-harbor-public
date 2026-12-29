// harbor-mac: the one binary that holds Agent Harbor's Calendars, Reminders and Mail-automation
// grants (the design notes, task 0035, night 1 2026-10-27).
//
//   harbor-mac version | help
//   harbor-mac status
//   harbor-mac cal  calendars | events --from D --to D [--calendar C | --target default|family]
//                   create --title T --start D --end D --url harbor://action/K [--target default|family] [--all-day] [--location L] [--notes N]
//                          [--alarms M,M,...]   (1.6.0, task 0120 S1b: alerts, minutes before the start)
//                   update (--id I | --url U) [--title ...] [--start D] [--end D] [--all-day] [--location L] [--notes N]
//                   delete --url harbor://action/K [--id I]
//   harbor-mac rem  lists | list (--list L | --target default|family|<slug>) [--include-completed]
//                   create --title T --url harbor://action/K [--target default|family|<slug>] [--notes N] [--due D] [--priority 0-9]
//                   complete --id I | update --id I [--title T] [--notes N] [--due D] [--priority P]
//   harbor-mac mail draft | send --approval A [--check-only] | hash   (payload: to, cc, bcc, subject, body, from)
//                   body --id N --account A --mailbox INBOX|Shelly
//   harbor-mac contacts get --id I | find --name Q | hash (contact fields [, id, modified])
//                   add --approval A [--check-only] | update --id I --approval A [--check-only]
//                   (fields on stdin: given_name, family_name, organization, emails, phones,
//                    postal_addresses, birthday; update also `modified`; task 0067; never delete)
//   harbor-mac mail send-html --approval A [--check-only] | render-html | check-smtp   (1.3.0, Sources/mailhtml.swift:
//                   formatted email over iCloud SMTP with the Keychain item only this binary can read)
//   harbor-mac mail junk | unjunk --message-id ID [--account A] | delete --message-id ID --approval A [--check-only]
//                   block --address A [--account A] | unblock --address A | action-hash --action X ...
//   harbor-mac messages status | hash | send --approval A [--check-only]   (1.5.0, Sources/actions.swift)
//   harbor-mac setup calendars | reminders | mail | contacts | smtp | messages   (only with a fresh setup flag)
//
// Any option can also come as a JSON object on stdin with `--input -` (keys = option names).
// Output: exactly one JSON object on stdout, {"ok": true, ...} or {"ok": false, "error": ...}.
//
// Exit codes: 0 ok, 1 internal error, 2 usage error, 3 not authorized (or helper not installed),
// 4 refused by policy, 5 timeout, 6 not found, 7 framework or app failure, 9 test stop (test
// builds only).
//
// Safety rules (why the code is shaped this way):
// - Never prompts in the background. Every command except `setup` reads the authorization
//   status first with calls that cannot prompt (EKEventStore.authorizationStatus,
//   AEDeterminePermissionToAutomateTarget with ask = false) and stops with exit 3 if it is not
//   granted. `setup` is the only path that requests access, and it refuses without an unexpired
//   setup flag file (~/agent-harbor/run/setup/harbor-mac, line 1 = expiry in epoch seconds).
// - Every policy check that needs no framework (targets, harbor:// URLs, approval rows, setup
//   flag, input shape) runs before any framework call, so a refusal never touches TCC.
// - Writes go only to the owner's calendars and Reminders lists named in the targets file
//   ~/agent-harbor/config/harbor-mac-targets.json (task 0061; fixed path, nothing else is read):
//     {"calendars": {"default": "Home", "family": "Family"},
//      "reminders": {"default": "Recordatorios", "family": "Family",
//                    "extra": {"super": "Super", "farmacia": "Farmacia"}}}
//   A name matches only an iCloud calendar/list with exactly that title (a Google calendar with
//   the same name never matches). The caller picks a role (`--target default|family`, default
//   `default`), never a name. A missing or invalid file refuses every write (fail closed).
//   1.4.0 (task 0089, targets v2, the design notes): Reminders may also name `extra`
//   lists, slug -> list name (slug [a-z0-9-]{1,24}, at most 30, every name used once, file at
//   most 16 KiB). `--target <slug>` writes to one of them; a slug not in the file is refused.
//   The coordinator writes only the `extra` section (from the lists the owner allowed by his
//   tap); `default` and `family` stay hand-written. Calendars keep only `default` and `family`.
//   Update, complete and delete touch only items in a target calendar/list (extra lists
//   included) that carry a harbor://action/ URL, i.e. items Shelly created; the owner's and his
//   family's items never.
//   `cal delete` needs that URL on the command line too. `mail send` needs an approved, unused,
//   unexpired approval whose payload hash matches the exact message, and burns it (one use).
//   `contacts add` / `contacts update` need the same kind of approval (action contacts.add /
//   contacts.update, hash over the exact change); update also refuses when the contact changed
//   since the approval was requested (its `modified` stamp is part of the hash). No delete exists.
// - Own responsible process: before any framework call the helper re-launches itself with the
//   "disclaim responsibility" spawn attribute, so TCC charges harbor-mac, not the worker's
//   Python or Claude Code. HARBOR_MAC_SKIP_DISCLAIM=1 skips that (on-demand LaunchAgent fallback).
// - Hard timeout: 20 s per command (120 s for `setup`, a human answers the dialog).
//
// Test builds (`build.sh --testing`, compiled with -D HARBOR_MAC_TESTING) also honor
// HARBOR_MAC_ROOT, HARBOR_MAC_TIMEOUT_S, HARBOR_MAC_NOW, HARBOR_MAC_STOP_BEFORE_FRAMEWORK and the `_sleep`
// command. Production builds ignore all of them.

import CoreServices
import Contacts
import CryptoKit
import Darwin
import EventKit
import Foundation
import SQLite3

let VERSION = "1.6.1"
// Build kind, kept as a literal in the binary: the installer refuses to install a testing build.
#if HARBOR_MAC_TESTING
    let BUILD_KIND = "harbor-mac-build:testing"
#else
    let BUILD_KIND = "harbor-mac-build:production"
#endif
let BUNDLE_ID = "com.agentharbor.harbor-mac"
let SHELLY = "Shelly"  // the hand-off mailbox name (mail body); no longer a calendar or list
let TARGET_SOURCE = "iCloud"  // targets match only calendars/lists of the iCloud source
let TARGET_ROLES = ["default", "family"]
let TARGETS_MAX_BYTES = 16 * 1024  // 1.4.0: targets v2 (was 4 KiB)
let MAX_EXTRA_LISTS = 30  // 1.4.0: reminders.extra entries
let HARBOR_URL_PREFIX = "harbor://action/"
let MAIL_BUNDLE = "com.apple.mail"
let DEFAULT_TIMEOUT_S = 20.0
let SETUP_TIMEOUT_S = 120.0
let MAX_INPUT_BYTES = 1_048_576
let SETUP_FLAG_MAX_AHEAD_S = 120 * 60 + 60  // same cap as the maintenance window flags
let MAX_ITEMS = 500
let MAIL_ALLOWED_MAILBOXES = ["INBOX", SHELLY]
// Date bounds for events Shelly writes (review fix, same numbers as engine/executor.py): the start
// no earlier than the start of yesterday and at most 400 days ahead; at most 14 days all-day or
// 24 h timed. Outside them: refused (exit 4, `event_dates_out_of_bounds`), before any framework.
let EVENT_MAX_AHEAD_S = 400.0 * 86400
let EVENT_MAX_ALLDAY_S = 14.0 * 86400
let EVENT_MAX_TIMED_S = 24.0 * 3600
// 1.6.0 (task 0120 S1b): alerts on an event Shelly creates, as minutes before its start (an
// all-day event starts at local midnight, so 360 = 18:00 the day before). At most 4, each
// 0...40320 (28 days); anything else is a usage error before any framework call.
let MAX_ALARMS = 4
let MAX_ALARM_MINUTES = 40320

enum Exit: Int32 {
    case ok = 0, internalError = 1, usage = 2, notAuthorized = 3, refused = 4, timeout = 5
    case notFound = 6, failed = 7, testStop = 9
}

struct Fail: Error {
    let code: Exit
    let error: String
    var detail: [String: Any] = [:]
}

func usage(_ message: String) -> Fail { Fail(code: .usage, error: "usage", detail: ["message": message]) }
func refused(_ error: String, _ detail: [String: Any] = [:]) -> Fail { Fail(code: .refused, error: error, detail: detail) }

// MARK: - Output (exactly one JSON object, written once, even with the watchdog racing)

let outLock = NSLock()
var outDone = false
var childPid: pid_t = 0

func writeAll(_ fd: Int32, _ data: Data) {
    data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
        guard var p = raw.baseAddress else { return }
        var left = raw.count
        while left > 0 {
            let n = Darwin.write(fd, p, left)
            if n < 0 { if errno == EINTR { continue }; return }
            p = p.advanced(by: n)
            left -= n
        }
    }
}

/// Writes the JSON object and ends the process. `_exit` (not `exit`) because the watchdog may
/// call this from its own thread while the main thread is inside a framework call.
func emit(_ obj: [String: Any], _ code: Exit) -> Never {
    outLock.lock()
    if outDone {
        outLock.unlock()
        while true { sleep(60) }  // the other writer is exiting the process
    }
    outDone = true
    var data = (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]))
        ?? Data("{\"ok\":false,\"error\":\"internal\",\"message\":\"unencodable output\"}".utf8)
    data.append(0x0A)
    writeAll(1, data)
    _exit(code.rawValue)
}

func emitFail(_ f: Fail) -> Never {
    var obj: [String: Any] = ["ok": false, "error": f.error]
    for (k, v) in f.detail { obj[k] = v }
    emit(obj, f.code)
}

func emitOK(_ obj: [String: Any]) -> Never {
    var o = obj
    o["ok"] = true
    emit(o, .ok)
}

// MARK: - Test-build switches (compiled out of production builds)

func testEnv(_ key: String) -> String? {
    #if HARBOR_MAC_TESTING
        return ProcessInfo.processInfo.environment[key]
    #else
        return nil
    #endif
}

var gParams: [String: Any] = [:]

/// Called right before anything that touches EventKit, AppleEvents, Mail or the disclaimed
/// re-launch. In a test build with HARBOR_MAC_STOP_BEFORE_FRAMEWORK set it stops here (exit 9),
/// which is how the tests prove every policy check ran first and no framework was reached.
/// Value "1" stops at every stage; "framework" lets the disclaimed re-launch happen first.
func gate(_ stage: String) {
    guard let stop = testEnv("HARBOR_MAC_STOP_BEFORE_FRAMEWORK"), !stop.isEmpty else { return }
    if stop == "framework" && stage == "spawn" { return }
    emit([
        "ok": false, "error": "test_stop", "stage": stage,
        "disclaimed": ProcessInfo.processInfo.environment["HARBOR_MAC_DISCLAIMED"] == "1",
        "input_keys": gParams.keys.sorted(),
    ], .testStop)
}

/// The current time. Test builds honor HARBOR_MAC_NOW (epoch seconds) so the date-bound tests do
/// not depend on the day they run; production builds always use the clock.
func nowDate() -> Date {
    if let s = testEnv("HARBOR_MAC_NOW"), let t = Double(s) { return Date(timeIntervalSince1970: t) }
    return Date()
}

// MARK: - Paths

func appRoot() -> String {
    if let r = testEnv("HARBOR_MAC_ROOT"), !r.isEmpty { return r }
    // The account's home from the user database, not $HOME, so a caller cannot move the
    // setup flag or the approval store by changing its environment.
    if let pw = getpwuid(getuid()), let dir = pw.pointee.pw_dir {
        return String(cString: dir) + "/agent-harbor"
    }
    return NSHomeDirectory() + "/agent-harbor"
}

func setupFlagPath() -> String { appRoot() + "/run/setup/harbor-mac" }
func dbPath() -> String { appRoot() + "/data/agent.sqlite" }
func usedApprovalsDir() -> String { appRoot() + "/run/harbor-mac/used-approvals" }
func targetsPath() -> String { appRoot() + "/config/harbor-mac-targets.json" }

// MARK: - Watchdog

func startWatchdog(_ seconds: Double) {
    let t = Thread {
        Thread.sleep(forTimeInterval: seconds)
        if childPid > 0 { kill(childPid, SIGKILL) }
        emit(["ok": false, "error": "timeout", "seconds": Int(seconds)], .timeout)
    }
    t.start()
}

// MARK: - Request parsing

enum Kind { case str, flag, list, int, json }  // json: any JSON value (stdin, or JSON text as an option)

// The contact fields Shelly may set (task 0067). No notes (needs a special entitlement), no photos.
let CONTACT_SPEC: [String: Kind] = [
    "given_name": .str, "family_name": .str, "organization": .str, "birthday": .str,
    "emails": .json, "phones": .json, "postal_addresses": .json,
]
// (declared before SPECS: main.swift globals are initialized top to bottom)

let SPECS: [String: [String: Kind]] = [
    "version": [:],
    "help": [:],
    "status": [:],
    "cal calendars": [:],
    "cal events": ["from": .str, "to": .str, "calendar": .str, "target": .str],
    // `calendar` / `list` stay known on writes only to refuse them with a clear error: a write
    // names a role (--target), never a calendar.
    "cal create": ["title": .str, "start": .str, "end": .str, "all-day": .flag, "location": .str,
                   "notes": .str, "url": .str, "calendar": .str, "target": .str, "alarms": .list],
    "cal update": ["id": .str, "url": .str, "title": .str, "start": .str, "end": .str, "all-day": .flag,
                   "location": .str, "notes": .str, "calendar": .str],
    "cal delete": ["url": .str, "id": .str],
    "rem lists": [:],
    "rem list": ["list": .str, "target": .str, "include-completed": .flag],
    "rem create": ["title": .str, "notes": .str, "due": .str, "priority": .int, "url": .str, "list": .str,
                   "target": .str],
    "rem complete": ["id": .str, "list": .str],
    "rem update": ["id": .str, "title": .str, "notes": .str, "due": .str, "priority": .int, "list": .str],
    "mail draft": ["to": .list, "cc": .list, "bcc": .list, "subject": .str, "body": .str, "from": .str],
    "mail send": ["approval": .str, "check-only": .flag, "to": .list, "cc": .list, "bcc": .list,
                  "subject": .str, "body": .str, "from": .str],
    "mail hash": ["to": .list, "cc": .list, "bcc": .list, "subject": .str, "body": .str, "from": .str],
    "mail body": ["id": .str, "account": .str, "mailbox": .str],
    "contacts get": ["id": .str],
    "contacts find": ["name": .str],
    "contacts hash": CONTACT_SPEC.merging(["id": .str, "modified": .str]) { a, _ in a },
    "contacts add": CONTACT_SPEC.merging(["approval": .str, "check-only": .flag]) { a, _ in a },
    "contacts update": CONTACT_SPEC.merging(["approval": .str, "check-only": .flag, "id": .str, "modified": .str]) { a, _ in a },
    "setup calendars": [:],
    "setup reminders": [:],
    "setup mail": [:],
    "setup contacts": [:],
    // 1.3.0 (release 2 review B1): formatted email through the helper (Sources/mailhtml.swift)
    "mail send-html": ["approval": .str, "check-only": .flag, "to": .list, "cc": .list, "bcc": .list,
                       "subject": .str, "body": .str, "from": .str, "format": .str],
    "mail render-html": ["body": .str],
    "mail check-smtp": [:],
    "setup smtp": ["password-stdin": .flag, "account": .str],
    // 1.5.0 (task 0104 H1): mail actions and text messages (Sources/actions.swift)
    "mail junk": ["message-id": .str, "account": .str],
    "mail unjunk": ["message-id": .str, "account": .str],
    "mail delete": ["message-id": .str, "account": .str, "approval": .str, "check-only": .flag],
    "mail block": ["address": .str, "account": .str],
    "mail unblock": ["address": .str],
    "mail action-hash": ["action": .str, "message-id": .str, "account": .str, "address": .str],
    "messages status": [:],
    "messages hash": ["to": .str, "chat": .str, "service": .str, "body": .str],
    "messages send": ["approval": .str, "check-only": .flag, "to": .str, "chat": .str, "service": .str, "body": .str],
    "setup messages": [:],
]


let GROUPS_WITH_SUBCOMMAND: Set<String> = ["cal", "rem", "mail", "contacts", "setup", "messages"]

struct Request {
    var name: String  // "cal create", "status", ...
    var params: [String: Any]
    var stdinData: Data?
}

func isBool(_ v: Any) -> Bool {
    guard let n = v as? NSNumber else { return false }
    return CFGetTypeID(n as CFTypeRef) == CFBooleanGetTypeID()
}

func splitList(_ s: String) -> [String] {
    s.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
}

func parseRequest(_ argv: [String]) throws -> Request {
    guard let group = argv.first else { throw usage("no command; try `harbor-mac help`") }
    var name = group
    var rest = Array(argv.dropFirst())
    if GROUPS_WITH_SUBCOMMAND.contains(group) {
        guard let sub = rest.first, !sub.hasPrefix("--") else { throw usage("`\(group)` needs a subcommand") }
        name = group + " " + sub
        rest = Array(rest.dropFirst())
    }
    #if HARBOR_MAC_TESTING
        if name == "_sleep" {
            return Request(name: name, params: ["seconds": Double(rest.first ?? "") ?? 1], stdinData: nil)
        }
    #endif
    guard let spec = SPECS[name] else { throw usage("unknown command `\(name)`") }

    var params: [String: Any] = [:]
    var readStdin = false
    var i = 0
    while i < rest.count {
        let tok = rest[i]
        guard tok.hasPrefix("--"), tok.count > 2 else { throw usage("unexpected argument `\(tok)`") }
        let key = String(tok.dropFirst(2))
        if key == "input" {
            guard i + 1 < rest.count, rest[i + 1] == "-" else { throw usage("--input takes `-` (JSON on stdin)") }
            guard !readStdin else { throw usage("--input given twice") }
            readStdin = true
            i += 2
            continue
        }
        guard let kind = spec[key] else { throw usage("unknown option --\(key) for `\(name)`") }
        guard params[key] == nil else { throw usage("--\(key) given twice") }
        if kind == .flag {
            params[key] = true
            i += 1
            continue
        }
        guard i + 1 < rest.count else { throw usage("--\(key) needs a value") }
        let value = rest[i + 1]
        switch kind {
        case .str: params[key] = value
        case .list: params[key] = splitList(value)
        case .int:
            guard let n = Int(value) else { throw usage("--\(key) must be an integer") }
            params[key] = n
        case .json:
            guard let v = try? JSONSerialization.jsonObject(with: Data(value.utf8), options: [.fragmentsAllowed]) else {
                throw usage("--\(key) must be JSON")
            }
            params[key] = v
        case .flag: break
        }
        i += 2
    }

    var stdinData: Data?
    if readStdin {
        let data = FileHandle.standardInput.readData(ofLength: MAX_INPUT_BYTES + 1)
        guard data.count <= MAX_INPUT_BYTES else { throw usage("stdin input is larger than 1 MiB") }
        stdinData = data
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw usage("stdin is not a JSON object")
        }
        for (key, v) in obj {
            guard let kind = spec[key] else { throw usage("unknown key `\(key)` for `\(name)`") }
            guard params[key] == nil else { throw usage("`\(key)` given both as an option and on stdin") }
            switch kind {
            case .str:
                guard let s = v as? String else { throw usage("`\(key)` must be a string") }
                params[key] = s
            case .flag:
                guard isBool(v), let b = v as? Bool else { throw usage("`\(key)` must be true or false") }
                if b { params[key] = true }
            case .list:
                if let s = v as? String { params[key] = splitList(s) } else {
                    guard let a = v as? [Any], a.allSatisfy({ $0 is String }) else {
                        throw usage("`\(key)` must be a list of strings")
                    }
                    params[key] = (a as! [String]).map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
                }
            case .int:
                guard !isBool(v), let n = v as? NSNumber, n.doubleValue == Double(n.intValue) else {
                    throw usage("`\(key)` must be an integer")
                }
                params[key] = n.intValue
            case .json:
                params[key] = v
            }
        }
    }
    return Request(name: name, params: params, stdinData: stdinData)
}

// MARK: - Pure validation helpers

func hasControl(_ s: String, allowNewlines: Bool) -> Bool {
    for u in s.unicodeScalars {
        if u.value == 0 { return true }
        if u.value < 0x20 || u.value == 0x7F {
            if allowNewlines && (u == "\n" || u == "\r" || u == "\t") { continue }
            return true
        }
    }
    return false
}

func text(_ p: [String: Any], _ key: String, max: Int, required: Bool = false, multiline: Bool = false) throws -> String? {
    guard let v = p[key] as? String else {
        if required { throw usage("--\(key) is required") }
        return nil
    }
    if required && v.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { throw usage("--\(key) is empty") }
    if v.count > max { throw usage("--\(key) is longer than \(max) characters") }
    if hasControl(v, allowNewlines: multiline) { throw usage("--\(key) contains control characters") }
    return v
}

/// A harbor action key: "harbor://action/" then 1-128 of [A-Za-z0-9._:-]. Checked by hand
/// (no regex: ICU's `$` would also accept a trailing newline).
func isHarborURL(_ s: String) -> Bool {
    guard s.hasPrefix(HARBOR_URL_PREFIX) else { return false }
    let key = s.dropFirst(HARBOR_URL_PREFIX.count)
    guard (1...128).contains(key.unicodeScalars.count) else { return false }
    return key.unicodeScalars.allSatisfy { u in
        (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || (u >= "0" && u <= "9") || u == "." || u == "_" || u == ":" || u == "-"
    }
}

func isEmail(_ s: String) -> Bool {
    // ASCII only (task 0065 review): no look-alike Unicode in an address that was approved.
    guard s.unicodeScalars.allSatisfy({ $0.isASCII }) else { return false }
    guard s.count <= 254, !hasControl(s, allowNewlines: false) else { return false }
    let bad: Set<Character> = [" ", "<", ">", ",", ";", ":", "\"", "(", ")", "[", "]", "\\"]
    guard !s.contains(where: { bad.contains($0) || $0.isWhitespace }) else { return false }
    let parts = s.split(separator: "@", omittingEmptySubsequences: false)
    guard parts.count == 2, !parts[0].isEmpty else { return false }
    let domain = parts[1]
    return domain.contains(".") && !domain.hasPrefix(".") && !domain.hasSuffix(".") && !domain.contains("..")
}

/// A display name in a From line (task 0072): letters (ASCII or Latin-1/Latin Extended-A/B), spaces
/// and . ' - only, 1-64 characters, no leading/trailing or double spaces. No quotes, angle brackets,
/// commas or control characters, so "Name <addr>" cannot carry a second address.
func isDisplayName(_ s: String) -> Bool {
    guard (1...64).contains(s.count), !s.hasPrefix(" "), !s.hasSuffix(" "), !s.contains("  ") else { return false }
    return s.unicodeScalars.allSatisfy { u in
        let v = u.value
        return (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || u == " " || u == "." || u == "'" || u == "-"
            || ((0xC0...0x24F).contains(v) && v != 0xD7 && v != 0xF7)
    }
}

/// The `from` of a mail payload: a bare address, or "Display Name <address>" (task 0072). The whole
/// string is what is hashed and what Mail gets as the sender; the address part stays ASCII-only.
func isSender(_ s: String) -> Bool {
    if isEmail(s) { return true }
    guard s.hasSuffix(">"), let open = s.range(of: " <", options: .backwards) else { return false }
    let name = String(s[s.startIndex..<open.lowerBound])
    let addr = String(s[open.upperBound..<s.index(before: s.endIndex)])
    return isDisplayName(name) && isEmail(addr)
}

func isToken(_ s: String, max: Int) -> Bool {
    (1...max).contains(s.count) && s.unicodeScalars.allSatisfy { u in
        (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || (u >= "0" && u <= "9") || u == "_" || u == "-"
    }
}

// MARK: - Targets (the owner's own calendars and lists, from the fixed config file)

struct Targets {
    var calendars: [String: String]  // role -> title ("default" always present)
    var reminders: [String: String]  // role or extra slug (1.4.0) -> title

    func names(_ t: EKEntityType) -> [String: String] { t == .event ? calendars : reminders }
}

func targetsInvalid(_ reason: String) -> Fail {
    refused("targets_not_configured", ["reason": reason, "file": targetsPath()])
}

/// An extra list slug (1.4.0): 1-24 of [a-z0-9-], never a role name.
func isSlug(_ s: String) -> Bool {
    guard (1...24).contains(s.utf8.count), !TARGET_ROLES.contains(s) else { return false }
    return s.utf8.allSatisfy { ($0 >= 0x61 && $0 <= 0x7A) || ($0 >= 0x30 && $0 <= 0x39) || $0 == 0x2D }
}

/// Reads and checks the targets file. Pure (no framework): runs inside validate(). Any problem
/// refuses (exit 4): a missing file, a symlink, another owner, group/world writable, too big,
/// not JSON, unknown keys, a missing default, a bad name, the same name for two targets, or (1.4.0)
/// a bad `reminders.extra` section (not an object, a bad slug, more than 30 lists).
func loadTargets() throws -> Targets {
    let path = targetsPath()
    var st = stat()
    guard lstat(path, &st) == 0 else { throw targetsInvalid("no targets file") }
    guard (st.st_mode & S_IFMT) == S_IFREG else { throw targetsInvalid("not a regular file") }
    guard st.st_uid == getuid() else { throw targetsInvalid("owned by another user") }
    guard (st.st_mode & 0o022) == 0 else { throw targetsInvalid("writable by group or others") }
    guard st.st_size <= TARGETS_MAX_BYTES else { throw targetsInvalid("larger than 16 KiB") }
    guard let data = FileManager.default.contents(atPath: path),
          let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
        throw targetsInvalid("not a JSON object")
    }
    for k in obj.keys where k != "calendars" && k != "reminders" && !k.hasPrefix("_") {
        throw targetsInvalid("unknown key \(k)")
    }
    func checkedName(_ v: Any, _ where_: String) throws -> String {
        guard let name = v as? String, !name.trimmingCharacters(in: .whitespaces).isEmpty,
              name.count <= 200, !hasControl(name, allowNewlines: false) else {
            throw targetsInvalid("\(where_) is not a calendar name")
        }
        return name
    }
    // allowExtra: only reminders may carry the 1.4.0 `extra` lists; calendars keep two roles.
    func section(_ key: String, allowExtra: Bool) throws -> [String: String] {
        guard let sec = obj[key] as? [String: Any] else { throw targetsInvalid("\(key) is missing") }
        var out: [String: String] = [:]
        for (role, v) in sec {
            if allowExtra && role == "extra" {
                guard let ex = v as? [String: Any] else { throw targetsInvalid("\(key).extra is not an object") }
                guard ex.count <= MAX_EXTRA_LISTS else { throw targetsInvalid("\(key).extra has more than \(MAX_EXTRA_LISTS) lists") }
                for (slug, n) in ex {
                    guard isSlug(slug) else { throw targetsInvalid("\(key).extra.\(slug) is not a list slug") }
                    out[slug] = try checkedName(n, "\(key).extra.\(slug)")
                }
                continue
            }
            guard TARGET_ROLES.contains(role) else { throw targetsInvalid("\(key).\(role) is not a role") }
            out[role] = try checkedName(v, "\(key).\(role)")
        }
        guard out["default"] != nil else { throw targetsInvalid("\(key).default is missing") }
        if let f = out["family"], f == out["default"] { throw targetsInvalid("\(key) default and family are the same") }
        // one target per list: a name used twice would make the target of a write unclear
        guard Set(out.values).count == out.count else { throw targetsInvalid("\(key) names the same list twice") }
        return out
    }
    return Targets(calendars: try section("calendars", allowExtra: false),
                   reminders: try section("reminders", allowExtra: true))
}

/// The role a write or a lookup asks for: --target default|family, `default` when absent. For
/// Reminders (1.4.0) also an extra list slug; whether that slug is in the file is checked by the
/// caller (requireWriteTarget / requireTargetConfigured / targetCalendar), never assumed.
func targetRole(_ p: [String: Any], _ t: EKEntityType) throws -> String {
    guard let v = p["target"] as? String else { return "default" }
    if TARGET_ROLES.contains(v) { return v }
    if t == .reminder && isSlug(v) { return v }
    throw usage(t == .reminder ? "--target must be default, family or a list slug of the targets file"
                               : "--target must be default or family")
}

/// A lookup by target: the role or slug must be configured in the targets file (pure).
func requireTargetConfigured(_ p: [String: Any], _ t: EKEntityType) throws {
    let role = try targetRole(p, t)
    let tg = try loadTargets()
    guard tg.names(t)[role] != nil else {
        throw refused("target_not_configured", ["target": role, "service": t == .event ? "calendars" : "reminders"])
    }
}

/// Validates a create: no calendar/list name from the caller, a known role that is configured.
func requireWriteTarget(_ p: [String: Any], _ t: EKEntityType) throws {
    for key in ["calendar", "list"] where p[key] != nil {
        throw refused("target_by_name_not_allowed", ["given": "\(p[key]!)", "use": "--target default|family|<slug>"])
    }
    let role = try targetRole(p, t)
    let tg = try loadTargets()
    guard tg.names(t)[role] != nil else {
        throw refused("target_not_configured", ["target": role, "service": t == .event ? "calendars" : "reminders"])
    }
}

func parseDate(_ s: String, _ key: String) throws -> (date: Date, dateOnly: Bool) {
    let posix = Locale(identifier: "en_US_POSIX")
    if s.count == 10, s.unicodeScalars.allSatisfy({ ($0 >= "0" && $0 <= "9") || $0 == "-" }) {
        let f = DateFormatter()
        f.locale = posix
        f.timeZone = TimeZone.current
        f.dateFormat = "yyyy-MM-dd"
        f.isLenient = false
        if let d = f.date(from: s) { return (d, true) }
    }
    let iso = ISO8601DateFormatter()
    iso.formatOptions = [.withInternetDateTime]
    if let d = iso.date(from: s) { return (d, false) }
    iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let d = iso.date(from: s) { return (d, false) }
    throw usage("--\(key) is not an ISO 8601 date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS+HH:MM)")
}

func optDate(_ p: [String: Any], _ key: String) throws -> (date: Date, dateOnly: Bool)? {
    guard let s = p[key] as? String else { return nil }
    return try parseDate(s, key)
}

/// 1.6.0: `--alarms` as minutes before the start (see MAX_ALARMS). Empty or missing: no alerts.
func alarmMinutes(_ p: [String: Any]) throws -> [Int] {
    guard let raw = p["alarms"] as? [String] else { return [] }
    guard raw.count <= MAX_ALARMS else { throw usage("at most \(MAX_ALARMS) alarms") }
    return try raw.map { s in
        guard let m = Int(s), m >= 0, m <= MAX_ALARM_MINUTES else {
            throw usage("--alarms takes minutes before the start, 0...\(MAX_ALARM_MINUTES)")
        }
        return m
    }
}

/// Event date bounds (see EVENT_MAX_*). `start` / `end` may be nil on an update that changes only
/// one of them; the duration is checked when both are known.
func checkEventBounds(start: Date?, end: Date?, allDay: Bool) throws {
    let now = nowDate()
    let floor = Calendar.current.startOfDay(for: now).addingTimeInterval(-86400)
    if let s = start {
        if s < floor { throw refused("event_dates_out_of_bounds", ["reason": "start is more than a day in the past"]) }
        if s > now.addingTimeInterval(EVENT_MAX_AHEAD_S) {
            throw refused("event_dates_out_of_bounds", ["reason": "start is more than 400 days ahead"])
        }
    }
    if let s = start, let e = end, e.timeIntervalSince(s) > (allDay ? EVENT_MAX_ALLDAY_S : EVENT_MAX_TIMED_S) {
        throw refused("event_dates_out_of_bounds", ["reason": allDay ? "longer than 14 days" : "longer than 24 hours"])
    }
}

func fmtDate(_ d: Date?) -> Any {
    guard let d = d else { return NSNull() }
    let f = ISO8601DateFormatter()
    f.timeZone = TimeZone.current
    f.formatOptions = [.withInternetDateTime]
    return f.string(from: d)
}

// MARK: - Mail payload and its hash (shared contract with the executor)

struct MailPayload {
    var to: [String], cc: [String], bcc: [String]
    var subject: String, body: String, from: String

    /// The object the approval is bound to. Python computes the same hash with
    /// sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).
    var canonicalObject: [String: Any] {
        ["action": "mail.send", "to": to, "cc": cc, "bcc": bcc, "subject": subject, "body": body, "from": from]
    }
}

func mailPayload(_ p: [String: Any], requireTo: Bool) throws -> MailPayload {
    let to = p["to"] as? [String] ?? []
    let cc = p["cc"] as? [String] ?? []
    let bcc = p["bcc"] as? [String] ?? []
    if requireTo && to.isEmpty { throw usage("--to needs at least one address") }
    let all = to + cc + bcc
    guard all.count <= 20 else { throw usage("at most 20 recipients") }
    for a in all where !isEmail(a) { throw usage("not an email address: \(a)") }
    let from = try text(p, "from", max: 330) ?? ""
    if !from.isEmpty && !isSender(from) { throw usage("--from is not an email address or \"Name <address>\"") }
    let subject = try text(p, "subject", max: 300) ?? ""
    // The body may hold any character but NUL (it is data for Mail, and it is hashed exactly).
    let body = p["body"] as? String ?? ""
    if body.count > 200_000 { throw usage("--body is longer than 200000 characters") }
    if body.unicodeScalars.contains(where: { $0.value == 0 }) { throw usage("--body contains NUL") }
    return MailPayload(to: to, cc: cc, bcc: bcc, subject: subject, body: body, from: from)
}

/// JSON text identical to Python's json.dumps(sort_keys=True, separators=(",", ":"),
/// ensure_ascii=False) for strings, lists and string-keyed objects.
func canonicalJSON(_ v: Any) -> String {
    if let s = v as? String {
        var out = "\""
        for u in s.unicodeScalars {
            switch u {
            case "\"": out += "\\\""
            case "\\": out += "\\\\"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            case "\u{08}": out += "\\b"
            case "\u{0C}": out += "\\f"
            default:
                if u.value < 0x20 { out += String(format: "\\u%04x", u.value) } else { out.unicodeScalars.append(u) }
            }
        }
        return out + "\""
    }
    if let a = v as? [Any] { return "[" + a.map(canonicalJSON).joined(separator: ",") + "]" }
    if let d = v as? [String: Any] {
        let keys = d.keys.sorted { Array($0.unicodeScalars.map { $0.value }).lexicographicallyPrecedes($1.unicodeScalars.map { $0.value }) }
        return "{" + keys.map { canonicalJSON($0) + ":" + canonicalJSON(d[$0]!) }.joined(separator: ",") + "}"
    }
    return "null"
}

func payloadHash(_ m: MailPayload) -> String {
    let digest = SHA256.hash(data: Data(canonicalJSON(m.canonicalObject).utf8))
    return digest.map { String(format: "%02x", $0) }.joined()
}

// MARK: - Contact payloads and their hashes (task 0067; shared contract with agent_harbor.ask)
//
// A contact change is a JSON object with any of: given_name, family_name, organization (strings),
// birthday ("YYYY-MM-DD", "--MM-DD" without a year, or "" to clear), emails and phones (lists of
// {"label", "value"}), postal_addresses (list of {"label", "street", "city", "state",
// "postal_code", "country"}). A missing label is "other"; missing address parts are "". A list
// replaces the contact's whole list (to keep an item, include it). Normalization is only these
// defaults, so Python (agent_harbor.ask.check_contact) produces the same canonical object.
//
//   add:    sha256(canonical({"action": "contacts.add", "contact": <fields>}))
//   update: sha256(canonical({"action": "contacts.update", "id": I, "modified": M, "changes": <fields>}))
//
// M, the modification stamp, is sha256(canonical(record)) of the contact as it is now, where
// record has all seven keys (the shape `contacts get` prints). Contacts has no public modification
// date, so the stamp is a fingerprint of every field the helper reads or writes: if any of them
// changed after the approval was requested, update refuses (`contact_changed`).

let CONTACT_ADD = "contacts.add"
let CONTACT_UPDATE = "contacts.update"
let CONTACT_STRING_KEYS: [(String, Int)] = [("given_name", 100), ("family_name", 100), ("organization", 200)]
let ADDRESS_PARTS: [(String, Int, Bool)] = [  // key, max length, multiline
    ("street", 300, true), ("city", 100, false), ("state", 100, false), ("postal_code", 40, false), ("country", 100, false),
]
let MAX_CONTACT_ITEMS = 20

func sha256Hex(_ s: String) -> String {
    SHA256.hash(data: Data(s.utf8)).map { String(format: "%02x", $0) }.joined()
}

func contactLabel(_ v: Any?, _ where_: String) throws -> String {
    guard let v = v else { return "other" }
    guard let s = v as? String, (1...40).contains(s.count), !hasControl(s, allowNewlines: false) else {
        throw usage("\(where_).label must be 1-40 characters")
    }
    return s
}

func isPhone(_ s: String) -> Bool {
    guard (3...40).contains(s.count) else { return false }
    let allowed = Set("0123456789 +-().,;/*#xX")
    return s.allSatisfy { allowed.contains($0) } && s.filter({ $0.isNumber }).count >= 3
}

/// "YYYY-MM-DD" (a real date) or "--MM-DD" (no year). Returns (year?, month, day).
func parseBirthday(_ s: String) -> (Int?, Int, Int)? {
    let digits: (Substring) -> Int? = { $0.allSatisfy { $0.isASCII && $0.isNumber } ? Int($0) : nil }
    var year: Int?
    var md: Substring
    if s.count == 7, s.hasPrefix("--") {
        md = s.dropFirst(2)
    } else if s.count == 10, s[s.index(s.startIndex, offsetBy: 4)] == "-" {
        guard let y = digits(s.prefix(4)), y >= 1800, y <= 2200 else { return nil }
        year = y
        md = s.dropFirst(5)
    } else { return nil }
    let parts = md.split(separator: "-", omittingEmptySubsequences: false)
    guard parts.count == 2, parts[0].count == 2, parts[1].count == 2, let m = digits(parts[0]), let d = digits(parts[1]),
          (1...12).contains(m), d >= 1 else { return nil }
    var c = DateComponents()
    c.year = year ?? 2000  // a leap year, so --02-29 is valid
    c.month = m
    let cal = Calendar(identifier: .gregorian)
    guard let first = cal.date(from: c), let range = cal.range(of: .day, in: .month, for: first), range.contains(d) else { return nil }
    return (year, m, d)
}

/// Checks and normalizes the contact fields present in `p` (only those). Pure.
func contactFields(_ p: [String: Any]) throws -> [String: Any] {
    var out: [String: Any] = [:]
    for (key, max) in CONTACT_STRING_KEYS {
        if let v = try text(p, key, max: max) { out[key] = v }
    }
    if let b = p["birthday"] {
        guard let s = b as? String else { throw usage("birthday must be a string") }
        guard s.isEmpty || parseBirthday(s) != nil else { throw usage("birthday must be YYYY-MM-DD or --MM-DD") }
        out["birthday"] = s
    }
    func items(_ key: String) throws -> [[String: Any]]? {
        guard let v = p[key] else { return nil }
        guard let a = v as? [Any] else { throw usage("\(key) must be a list") }
        guard a.count <= MAX_CONTACT_ITEMS else { throw usage("\(key): at most \(MAX_CONTACT_ITEMS) items") }
        return try a.enumerated().map { i, item in
            guard let d = item as? [String: Any] else { throw usage("\(key)[\(i)] must be an object") }
            return d
        }
    }
    for key in ["emails", "phones"] {
        guard let list = try items(key) else { continue }
        out[key] = try list.enumerated().map { i, d -> [String: Any] in
            for k in d.keys where k != "label" && k != "value" { throw usage("\(key)[\(i)] has unknown key \(k)") }
            guard let value = d["value"] as? String else { throw usage("\(key)[\(i)].value is required") }
            if key == "emails" && !isEmail(value) { throw usage("not an email address: \(value)") }
            if key == "phones" && !isPhone(value) { throw usage("not a phone number: \(value)") }
            return ["label": try contactLabel(d["label"], "\(key)[\(i)]"), "value": value]
        }
    }
    if let list = try items("postal_addresses") {
        out["postal_addresses"] = try list.enumerated().map { i, d -> [String: Any] in
            let known = Set(["label"] + ADDRESS_PARTS.map { $0.0 })
            for k in d.keys where !known.contains(k) { throw usage("postal_addresses[\(i)] has unknown key \(k)") }
            var a: [String: Any] = ["label": try contactLabel(d["label"], "postal_addresses[\(i)]")]
            var any = false
            for (part, max, multi) in ADDRESS_PARTS {
                if d[part] != nil && !(d[part] is String) { throw usage("postal_addresses[\(i)].\(part) must be a string") }
                let v = d[part] as? String ?? ""
                if v.count > max || hasControl(v, allowNewlines: multi) { throw usage("postal_addresses[\(i)].\(part) is invalid") }
                any = any || !v.isEmpty
                a[part] = v
            }
            guard any else { throw usage("postal_addresses[\(i)] is empty") }
            return a
        }
    }
    return out
}

/// add: at least a name or an organization. Returns the fields.
func contactAddFields(_ p: [String: Any]) throws -> [String: Any] {
    let f = try contactFields(p)
    let named = ["given_name", "family_name", "organization"].contains { !((f[$0] as? String) ?? "").trimmingCharacters(in: .whitespaces).isEmpty }
    guard named else { throw usage("a new contact needs given_name, family_name or organization") }
    return f
}

func isHex64(_ s: String) -> Bool {
    s.count == 64 && s.unicodeScalars.allSatisfy { ($0 >= "0" && $0 <= "9") || ($0 >= "a" && $0 <= "f") }
}

/// update: the contact id, its modification stamp and at least one field to change.
func contactUpdateParts(_ p: [String: Any]) throws -> (id: String, modified: String, changes: [String: Any]) {
    guard let id = try text(p, "id", max: 200, required: true) else { throw usage("--id is required") }
    guard let m = p["modified"] as? String else { throw usage("modified (from `contacts get`) is required") }
    guard isHex64(m) else { throw usage("modified must be 64 lower-case hex characters") }
    let changes = try contactFields(p)
    guard !changes.isEmpty else { throw usage("nothing to update") }
    return (id, m, changes)
}

func contactAddHash(_ f: [String: Any]) -> String {
    sha256Hex(canonicalJSON(["action": CONTACT_ADD, "contact": f] as [String: Any]))
}

func contactUpdateHash(id: String, modified: String, changes: [String: Any]) -> String {
    sha256Hex(canonicalJSON(["action": CONTACT_UPDATE, "id": id, "modified": modified, "changes": changes] as [String: Any]))
}

// MARK: - Approvals (read-only in agent.sqlite, plus the helper's own one-use ledger)

/// Contract with the package that owns approvals (Ask tool / executor): a table or view named
/// `harbor_mac_approval` in agent.sqlite with columns approval_id, action ('mail.send',
/// 'contacts.add' or 'contacts.update', task 0067),
/// payload_hash (hex sha256 as above), decision ('approved'), expires_at (epoch seconds),
/// used_at (NULL while unused). Anything missing or different fails closed.
func checkApproval(_ id: String, hash: String, action: String = "mail.send") throws {
    let marker = usedApprovalsDir() + "/" + id
    var st = stat()
    if lstat(marker, &st) == 0 { throw refused("approval_used", ["approval": id]) }

    var db: OpaquePointer?
    let path = dbPath()
    guard sqlite3_open_v2(path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let h = db else {
        sqlite3_close(db)
        throw refused("approval_store_unavailable", ["approval": id])
    }
    defer { sqlite3_close(h) }
    sqlite3_busy_timeout(h, 2000)
    var stmt: OpaquePointer?
    let sql = "SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval WHERE approval_id = ?1"
    guard sqlite3_prepare_v2(h, sql, -1, &stmt, nil) == SQLITE_OK, let s = stmt else {
        throw refused("approval_store_unavailable", ["approval": id])
    }
    defer { sqlite3_finalize(s) }
    let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
    sqlite3_bind_text(s, 1, id, -1, transient)
    let rc = sqlite3_step(s)
    guard rc == SQLITE_ROW else {
        if rc == SQLITE_DONE { throw refused("approval_not_found", ["approval": id]) }
        throw refused("approval_store_unavailable", ["approval": id])
    }
    func col(_ i: Int32) -> String? {
        guard let c = sqlite3_column_text(s, i) else { return nil }
        return String(cString: c)
    }
    guard col(0) == action else { throw refused("approval_wrong_action", ["approval": id]) }
    guard col(2) == "approved" else { throw refused("approval_not_approved", ["approval": id]) }
    let expires = sqlite3_column_type(s, 3) == SQLITE_NULL ? 0 : sqlite3_column_double(s, 3)
    guard expires > Date().timeIntervalSince1970 else { throw refused("approval_expired", ["approval": id]) }
    guard sqlite3_column_type(s, 4) == SQLITE_NULL else { throw refused("approval_used", ["approval": id]) }
    guard let stored = col(1), stored.lowercased() == hash else {
        throw refused("approval_payload_mismatch", ["approval": id, "payload_hash": hash])
    }
}

/// Burns the approval in the helper's own ledger before the message leaves (O_EXCL: a second
/// send with the same id fails even if the executor has not marked the row yet). If the send
/// then fails, the approval stays used: a new send needs a new approval (fail closed).
func consumeApproval(_ id: String, hash: String) throws {
    let dir = usedApprovalsDir()
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
    let fd = open(dir + "/" + id, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0o600)
    guard fd >= 0 else {
        if errno == EEXIST { throw refused("approval_used", ["approval": id]) }
        throw Fail(code: .failed, error: "approval_ledger_unwritable", detail: ["approval": id])
    }
    writeAll(fd, Data("\(Int(Date().timeIntervalSince1970)) \(hash)\n".utf8))
    close(fd)
}

// MARK: - Setup flag

func checkSetupFlag() throws {
    let path = setupFlagPath()
    var st = stat()
    guard lstat(path, &st) == 0 else { throw refused("setup_not_open", ["reason": "no setup flag", "flag": path]) }
    guard (st.st_mode & S_IFMT) == S_IFREG else { throw refused("setup_not_open", ["reason": "flag is not a regular file"]) }
    guard st.st_uid == getuid() else { throw refused("setup_not_open", ["reason": "flag owned by another user"]) }
    guard let raw = try? String(contentsOfFile: path, encoding: .utf8) else {
        throw refused("setup_not_open", ["reason": "unreadable flag"])
    }
    let line = raw.split(separator: "\n", omittingEmptySubsequences: false).first.map(String.init) ?? ""
    guard (1...12).contains(line.count), line.allSatisfy({ $0.isASCII && $0.isNumber }), let until = Int(line) else {
        throw refused("setup_not_open", ["reason": "flag has no expiry"])
    }
    let now = Int(Date().timeIntervalSince1970)
    guard until > now else { throw refused("setup_not_open", ["reason": "flag expired"]) }
    guard until <= now + SETUP_FLAG_MAX_AHEAD_S else { throw refused("setup_not_open", ["reason": "flag too far ahead"]) }
}

// MARK: - Validation (pure: no framework call happens before this has passed)

/// Returns true when the command needs a framework (EventKit, AppleEvents) after validation.
func validate(_ r: Request) throws -> Bool {
    let p = r.params
    switch r.name {
    case "version", "help", "mail hash":
        if r.name == "mail hash" { _ = try mailPayload(p, requireTo: false) }
        return false
    case "status", "cal calendars", "rem lists":
        return true
    case "cal events":
        guard let from = try optDate(p, "from"), let to = try optDate(p, "to") else { throw usage("--from and --to are required") }
        guard to.date > from.date else { throw usage("--to must be after --from") }
        guard to.date.timeIntervalSince(from.date) <= 366 * 86400 else { throw usage("range longer than 366 days") }
        _ = try text(p, "calendar", max: 200)
        if p["target"] != nil {
            guard p["calendar"] == nil else { throw usage("--calendar and --target together") }
            try requireTargetConfigured(p, .event)
        }
        return true
    case "cal create":
        try requireWriteTarget(p, .event)
        guard let url = p["url"] as? String else { throw usage("--url harbor://action/<key> is required") }
        guard isHarborURL(url) else { throw refused("url_not_harbor_action", ["url": url]) }
        _ = try text(p, "title", max: 200, required: true)
        guard let start = try optDate(p, "start"), let end = try optDate(p, "end") else { throw usage("--start and --end are required") }
        let allDay = p["all-day"] as? Bool ?? false
        guard end.date > start.date || (allDay && end.date >= start.date) else { throw usage("--end must be after --start") }
        try checkEventBounds(start: start.date, end: end.date, allDay: allDay)
        _ = try text(p, "location", max: 200)
        _ = try text(p, "notes", max: 4000, multiline: true)
        _ = try alarmMinutes(p)
        return true
    case "cal update":
        if p["calendar"] != nil { throw refused("target_by_name_not_allowed", ["use": "update finds the event in the targets"]) }
        _ = try loadTargets()
        guard p["id"] != nil || p["url"] != nil else { throw usage("--id or --url is required") }
        if let url = p["url"] as? String, !isHarborURL(url) { throw refused("url_not_harbor_action", ["url": url]) }
        _ = try text(p, "id", max: 512)
        let changes = ["title", "start", "end", "all-day", "location", "notes"].filter { p[$0] != nil }
        guard !changes.isEmpty else { throw usage("nothing to update") }
        _ = try text(p, "title", max: 200)
        if p["title"] != nil, (p["title"] as! String).trimmingCharacters(in: .whitespaces).isEmpty { throw usage("--title is empty") }
        let us = try optDate(p, "start"), ue = try optDate(p, "end")
        if let s = us, let e = ue, !(e.date > s.date || ((p["all-day"] as? Bool ?? false) && e.date >= s.date)) {
            throw usage("--end must be after --start")
        }
        try checkEventBounds(start: us?.date, end: ue?.date, allDay: p["all-day"] as? Bool ?? false)
        _ = try text(p, "location", max: 200)
        _ = try text(p, "notes", max: 4000, multiline: true)
        return true
    case "cal delete":
        guard let url = p["url"] as? String else { throw usage("--url harbor://action/<key> is required") }
        guard isHarborURL(url) else { throw refused("url_not_harbor_action", ["url": url]) }
        _ = try text(p, "id", max: 512)
        _ = try loadTargets()
        return true
    case "rem list":
        if p["target"] != nil {
            guard p["list"] == nil else { throw usage("--list and --target together") }
            try requireTargetConfigured(p, .reminder)
        } else {
            _ = try text(p, "list", max: 200, required: true)
        }
        return true
    case "rem create":
        _ = try text(p, "title", max: 200, required: true)
        _ = try text(p, "notes", max: 4000, multiline: true)
        _ = try optDate(p, "due")
        if let pr = p["priority"] as? Int, !(0...9).contains(pr) { throw usage("--priority must be 0-9") }
        // Every reminder Shelly writes carries its action URL: that is what lets her complete or
        // update it later, and what keeps her off the owner's own reminders.
        guard let url = p["url"] as? String else { throw usage("--url harbor://action/<key> is required") }
        guard isHarborURL(url) else { throw refused("url_not_harbor_action", ["url": url]) }
        try requireWriteTarget(p, .reminder)
        return true
    case "rem complete", "rem update":
        if p["list"] != nil { throw refused("target_by_name_not_allowed", ["use": "the reminder is found in the targets"]) }
        _ = try loadTargets()
        _ = try text(p, "id", max: 512, required: true)
        if r.name == "rem update" {
            guard ["title", "notes", "due", "priority"].contains(where: { p[$0] != nil }) else { throw usage("nothing to update") }
            _ = try text(p, "title", max: 200)
            _ = try text(p, "notes", max: 4000, multiline: true)
            _ = try optDate(p, "due")
            if let pr = p["priority"] as? Int, !(0...9).contains(pr) { throw usage("--priority must be 0-9") }
        }
        return true
    case "mail draft":
        _ = try mailPayload(p, requireTo: false)
        return true
    case "mail send":
        guard let id = p["approval"] as? String else { throw usage("--approval <id> is required") }
        guard isToken(id, max: 64) else { throw usage("--approval must be 1-64 of [A-Za-z0-9_-]") }
        let m = try mailPayload(p, requireTo: true)
        try checkApproval(id, hash: payloadHash(m))
        return !(p["check-only"] as? Bool ?? false)
    case "mail body":
        guard let id = p["id"] as? String, id.count <= 10, !id.isEmpty, id.allSatisfy({ $0.isASCII && $0.isNumber }),
              let n = Int(id), n > 0, n <= Int(Int32.max) else { throw usage("--id must be a Mail message id (digits)") }
        _ = try text(p, "account", max: 100, required: true)
        guard let mb = p["mailbox"] as? String else { throw usage("--mailbox is required") }
        guard MAIL_ALLOWED_MAILBOXES.contains(mb) else { throw refused("mailbox_not_allowed", ["mailbox": mb]) }
        return true
    case "contacts get":
        _ = try text(p, "id", max: 200, required: true)
        return true
    case "contacts find":
        _ = try text(p, "name", max: 100, required: true)
        return true
    case "contacts hash":
        if p["id"] != nil || p["modified"] != nil { _ = try contactUpdateParts(p) } else { _ = try contactAddFields(p) }
        return false
    case "contacts add", "contacts update":
        // Same approval contract as `mail send` (action contacts.add / contacts.update).
        guard let ap = p["approval"] as? String else { throw usage("--approval <id> is required") }
        guard isToken(ap, max: 64) else { throw usage("--approval must be 1-64 of [A-Za-z0-9_-]") }
        if r.name == "contacts add" {
            try checkApproval(ap, hash: contactAddHash(try contactAddFields(p)), action: CONTACT_ADD)
        } else {
            let u = try contactUpdateParts(p)
            try checkApproval(ap, hash: contactUpdateHash(id: u.id, modified: u.modified, changes: u.changes),
                              action: CONTACT_UPDATE)
        }
        return !(p["check-only"] as? Bool ?? false)
    case "setup calendars", "setup reminders", "setup mail", "setup contacts":  // setup messages: actions.swift
        try checkSetupFlag()
        return true
    case "mail send-html", "mail render-html", "mail check-smtp", "setup smtp":
        return try validateSMTP(r)
    default:
        return try validateActions(r)  // 1.5.0 commands (Sources/actions.swift); unknown -> usage
    }
}

// MARK: - Disclaimed re-launch (own responsible process for TCC)

func executablePath() -> String {
    var size: UInt32 = 4096
    var buf = [CChar](repeating: 0, count: Int(size))
    if _NSGetExecutablePath(&buf, &size) == 0, let real = realpath(buf, nil) {
        defer { free(real) }
        return String(cString: real)
    }
    return CommandLine.arguments[0]
}

/// Re-runs this same command as a child spawned with responsibility disclaimed (what Terminal
/// and browsers do), waits for it and exits with its code; the child prints the JSON. The parent
/// forwards the stdin it already read. Never returns.
func relaunchDisclaimed(_ stdinData: Data?, timeout: Double) -> Never {
    gate("spawn")
    typealias SetDisclaim = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>?, Int32) -> Int32
    // RTLD_DEFAULT is ((void *) -2); the symbol is private libSystem API (no public header).
    guard let sym = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "responsibility_spawnattrs_setdisclaim") else {
        emitFail(Fail(code: .failed, error: "disclaim_unavailable",
                      detail: ["message": "cannot disclaim responsibility; use the LaunchAgent fallback (HARBOR_MAC_SKIP_DISCLAIM=1)"]))
    }
    let setDisclaim = unsafeBitCast(sym, to: SetDisclaim.self)
    var attr: posix_spawnattr_t?
    posix_spawnattr_init(&attr)
    guard setDisclaim(&attr, 1) == 0 else { emitFail(Fail(code: .failed, error: "disclaim_failed")) }

    var actions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&actions)
    var fds: [Int32] = [-1, -1]
    if stdinData != nil {
        guard pipe(&fds) == 0 else { emitFail(Fail(code: .failed, error: "pipe_failed")) }
        posix_spawn_file_actions_adddup2(&actions, fds[0], 0)
        posix_spawn_file_actions_addclose(&actions, fds[0])
        posix_spawn_file_actions_addclose(&actions, fds[1])
    }
    let path = executablePath()
    var env = ProcessInfo.processInfo.environment
    env["HARBOR_MAC_DISCLAIMED"] = "1"
    let argv: [UnsafeMutablePointer<CChar>?] = ([path] + Array(CommandLine.arguments.dropFirst())).map { strdup($0) } + [nil]
    let envp: [UnsafeMutablePointer<CChar>?] = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
    var pid: pid_t = 0
    let rc = posix_spawn(&pid, path, &actions, &attr, argv, envp)
    guard rc == 0 else { emitFail(Fail(code: .failed, error: "spawn_failed", detail: ["errno": Int(rc)])) }
    childPid = pid
    if let data = stdinData {
        close(fds[0])
        let w = fds[1]
        Thread { writeAll(w, data); close(w) }.start()  // a thread: the pipe may be smaller than the input
    }
    var status: Int32 = 0
    while waitpid(pid, &status, 0) == -1 && errno == EINTR {}
    let sig = status & 0x7F
    if sig == 0 { _exit((status >> 8) & 0xFF) }  // the child already wrote its JSON
    emitFail(Fail(code: .failed, error: "helper_child_signaled", detail: ["signal": Int(sig)]))
}

// MARK: - EventKit

func ekStatus(_ t: EKEntityType) -> String {
    switch EKEventStore.authorizationStatus(for: t) {
    case .fullAccess: return "authorized"
    case .writeOnly: return "write_only"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "not_determined"
    @unknown default: return "unknown"
    }
}

/// Status first (cannot prompt); the store is created only when access is already granted.
func requireEK(_ t: EKEntityType) throws -> EKEventStore {
    gate("eventkit")
    let s = ekStatus(t)
    guard s == "authorized" else {
        throw Fail(code: .notAuthorized, error: "not_authorized",
                   detail: ["service": t == .event ? "calendars" : "reminders", "status": s])
    }
    return EKEventStore()
}

/// True when the calendar/list has this exact title and belongs to the iCloud source.
func isICloud(_ c: EKCalendar, _ name: String) -> Bool {
    c.title == name && c.source?.title == TARGET_SOURCE && c.source?.sourceType == .calDAV
}

/// The one iCloud calendar/list configured for `role`. Missing: exit 6; several or read-only:
/// refused.
func targetCalendar(_ store: EKEventStore, _ t: EKEntityType, _ tg: Targets, _ role: String) throws -> EKCalendar {
    let what = t == .event ? "calendar" : "list"
    guard let name = tg.names(t)[role] else { throw refused("target_not_configured", ["target": role]) }
    let cs = store.calendars(for: t).filter { isICloud($0, name) }
    guard !cs.isEmpty else { throw Fail(code: .notFound, error: "target_\(what)_missing", detail: ["target": role, "name": name]) }
    guard cs.count == 1 else { throw refused("target_\(what)_ambiguous", ["target": role, "count": cs.count]) }
    guard cs[0].allowsContentModifications else { throw refused("target_\(what)_read_only", ["target": role]) }
    return cs[0]
}

/// Every configured target that exists (update/complete/delete look in all of them). None: exit 6.
func targetCalendars(_ store: EKEventStore, _ t: EKEntityType, _ tg: Targets) throws -> [EKCalendar] {
    var out: [EKCalendar] = []
    for role in tg.names(t).keys.sorted() {  // 1.4.0: default, family and every extra list
        do { out.append(try targetCalendar(store, t, tg, role)) } catch let f as Fail where f.code == .notFound { continue }
    }
    guard !out.isEmpty else { throw Fail(code: .notFound, error: t == .event ? "target_calendar_missing" : "target_list_missing") }
    return out
}

/// `target` is "default" / "family" (or, 1.4.0, an extra list slug) for a configured iCloud
/// target, null otherwise.
func calJSON(_ c: EKCalendar, _ names: [String: String]?) -> [String: Any] {
    // roles first, then (1.4.0) the extra list slugs in order
    let order = TARGET_ROLES + (names ?? [:]).keys.filter { !TARGET_ROLES.contains($0) }.sorted()
    let role = order.first { r in names?[r].map { isICloud(c, $0) } ?? false }
    return ["id": c.calendarIdentifier, "title": c.title, "source": c.source?.title ?? "",
            "writable": c.allowsContentModifications, "target": role ?? NSNull()]
}

func eventJSON(_ e: EKEvent) -> [String: Any] {
    var notes = e.notes ?? ""
    if notes.count > 2000 { notes = String(notes.prefix(2000)) }
    return ["id": e.eventIdentifier ?? "", "calendar": e.calendar?.title ?? "",
            "calendar_id": e.calendar?.calendarIdentifier ?? "", "title": e.title ?? "",
            "start": fmtDate(e.startDate), "end": fmtDate(e.endDate), "all_day": e.isAllDay,
            "location": e.location ?? "", "notes": notes, "url": e.url?.absoluteString ?? "",
            "has_attendees": e.hasAttendees]
}

func reminderJSON(_ r: EKReminder) -> [String: Any] {
    let due = r.dueDateComponents.flatMap { Calendar.current.date(from: $0) }
    return ["id": r.calendarItemIdentifier, "list": r.calendar?.title ?? "", "title": r.title ?? "",
            "notes": r.notes ?? "", "due": fmtDate(due), "completed": r.isCompleted,
            "completion_date": fmtDate(r.completionDate), "priority": r.priority,
            "url": r.url?.absoluteString ?? ""]
}

/// Events in the target calendars carrying this harbor URL. EventKit answers predicates of at
/// most 4 years, so the search covers one year back and three ahead in two windows.
func eventsWithURL(_ store: EKEventStore, _ cals: [EKCalendar], _ url: String) -> [EKEvent] {
    let now = Date(), year = 365.0 * 86400
    var seen = Set<String>(), out: [EKEvent] = []
    for (a, b) in [(now - year, now + year), (now + year, now + 3 * year)] {
        for e in store.events(matching: store.predicateForEvents(withStart: a, end: b, calendars: cals))
            where e.url?.absoluteString == url && !seen.contains(e.eventIdentifier ?? "") {
            seen.insert(e.eventIdentifier ?? "")
            out.append(e)
        }
    }
    return out
}

func fetchReminders(_ store: EKEventStore, _ pred: NSPredicate) -> [EKReminder] {
    let sem = DispatchSemaphore(value: 0)
    var result: [EKReminder] = []
    store.fetchReminders(matching: pred) { r in
        result = r ?? []
        sem.signal()
    }
    sem.wait()  // bounded by the watchdog
    return result
}

func dueComponents(_ d: (date: Date, dateOnly: Bool)) -> DateComponents {
    let units: Set<Calendar.Component> = d.dateOnly ? [.year, .month, .day] : [.year, .month, .day, .hour, .minute]
    var c = Calendar.current.dateComponents(units, from: d.date)
    c.calendar = Calendar.current
    c.timeZone = d.dateOnly ? nil : TimeZone.current
    return c
}

func runCal(_ r: Request) throws -> Never {
    let p = r.params
    let store = try requireEK(.event)
    switch r.name {
    case "cal calendars":
        let names = (try? loadTargets())?.calendars  // listing works without the file (no marks)
        emitOK(["calendars": store.calendars(for: .event).map { calJSON($0, names) }])
    case "cal events":
        let from = try parseDate(p["from"] as! String, "from").date, to = try parseDate(p["to"] as! String, "to").date
        var cals: [EKCalendar]?
        if p["target"] != nil {
            cals = [try targetCalendar(store, .event, try loadTargets(), try targetRole(p, .event))]
        } else if let want = p["calendar"] as? String {
            cals = store.calendars(for: .event).filter { $0.title == want || $0.calendarIdentifier == want }
            if cals!.isEmpty { throw Fail(code: .notFound, error: "calendar_not_found", detail: ["calendar": want]) }
        }
        let evs = store.events(matching: store.predicateForEvents(withStart: from, end: to, calendars: cals))
            .sorted { $0.startDate < $1.startDate }
        emitOK(["events": evs.prefix(MAX_ITEMS).map(eventJSON), "truncated": evs.count > MAX_ITEMS])
    case "cal create":
        let tg = try loadTargets()
        let cal = try targetCalendar(store, .event, tg, try targetRole(p, .event))
        let url = p["url"] as! String
        // idempotent on the harbor key, across every target (a retry never makes a second copy)
        if let existing = eventsWithURL(store, (try? targetCalendars(store, .event, tg)) ?? [cal], url).first {
            emitOK(["event": eventJSON(existing), "existing": true])
        }
        let e = EKEvent(eventStore: store)
        e.calendar = cal
        e.title = p["title"] as? String
        e.startDate = try parseDate(p["start"] as! String, "start").date
        e.endDate = try parseDate(p["end"] as! String, "end").date
        e.isAllDay = p["all-day"] as? Bool ?? false
        e.location = p["location"] as? String
        e.notes = p["notes"] as? String
        e.url = URL(string: url)
        for m in try alarmMinutes(p) { e.addAlarm(EKAlarm(relativeOffset: -Double(m) * 60)) }
        gate("eventkit-write")
        do { try store.save(e, span: .thisEvent, commit: true) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription])
        }
        emitOK(["event": eventJSON(e), "existing": false])
    case "cal update", "cal delete":
        let cals = try targetCalendars(store, .event, try loadTargets())
        var e: EKEvent?
        if let id = p["id"] as? String {
            e = store.event(withIdentifier: id)
        } else if let url = p["url"] as? String {
            let found = eventsWithURL(store, cals, url)
            guard found.count <= 1 else { throw refused("several_events_with_url", ["count": found.count]) }
            e = found.first
        }
        guard let ev = e else { throw Fail(code: .notFound, error: "event_not_found") }
        let ids = Set(cals.map { $0.calendarIdentifier })
        guard ids.contains(ev.calendar?.calendarIdentifier ?? "") else { throw refused("event_not_in_targets") }
        if let url = p["url"] as? String, ev.url?.absoluteString != url { throw refused("event_url_mismatch") }
        // Only Shelly's own events (they carry a harbor URL): never the owner's or his family's,
        // even though they sit in the same calendar.
        guard let u = ev.url?.absoluteString, isHarborURL(u) else { throw refused("event_not_harbor_action") }
        if r.name == "cal delete" {
            let json = eventJSON(ev)
            gate("eventkit-write")
            do { try store.remove(ev, span: .thisEvent, commit: true) } catch {
                throw Fail(code: .failed, error: "delete_failed", detail: ["message": error.localizedDescription])
            }
            emitOK(["deleted": json])
        }
        if let t = p["title"] as? String { ev.title = t }
        if let s = p["start"] as? String { ev.startDate = try parseDate(s, "start").date }
        if let s = p["end"] as? String { ev.endDate = try parseDate(s, "end").date }
        if let a = p["all-day"] as? Bool { ev.isAllDay = a }
        if let l = p["location"] as? String { ev.location = l }
        if let n = p["notes"] as? String { ev.notes = n }
        guard ev.endDate > ev.startDate || (ev.isAllDay && ev.endDate >= ev.startDate) else { throw usage("end must be after start") }
        // the bounds again on the resulting event (an update may move only one end)
        if p["start"] != nil || p["end"] != nil || p["all-day"] != nil {
            try checkEventBounds(start: ev.startDate, end: ev.endDate, allDay: ev.isAllDay)
        }
        gate("eventkit-write")
        do { try store.save(ev, span: .thisEvent, commit: true) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription])
        }
        emitOK(["event": eventJSON(ev)])
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

func runRem(_ r: Request) throws -> Never {
    let p = r.params
    let store = try requireEK(.reminder)
    switch r.name {
    case "rem lists":
        let names = (try? loadTargets())?.reminders
        emitOK(["lists": store.calendars(for: .reminder).map { calJSON($0, names) }])
    case "rem list":
        var cals: [EKCalendar]
        if p["target"] != nil {
            cals = [try targetCalendar(store, .reminder, try loadTargets(), try targetRole(p, .reminder))]
        } else {
            let want = p["list"] as! String
            cals = store.calendars(for: .reminder).filter { $0.title == want || $0.calendarIdentifier == want }
            guard !cals.isEmpty else { throw Fail(code: .notFound, error: "list_not_found", detail: ["list": want]) }
        }
        var items = fetchReminders(store, store.predicateForReminders(in: cals))
        if !(p["include-completed"] as? Bool ?? false) { items = items.filter { !$0.isCompleted } }
        emitOK(["reminders": items.prefix(MAX_ITEMS).map(reminderJSON), "truncated": items.count > MAX_ITEMS])
    case "rem create":
        let tg = try loadTargets()
        let cal = try targetCalendar(store, .reminder, tg, try targetRole(p, .reminder))
        let all = (try? targetCalendars(store, .reminder, tg)) ?? [cal]
        if let url = p["url"] as? String,
           let existing = fetchReminders(store, store.predicateForReminders(in: all)).first(where: { $0.url?.absoluteString == url }) {
            emitOK(["reminder": reminderJSON(existing), "existing": true])
        }
        let rem = EKReminder(eventStore: store)
        rem.calendar = cal
        rem.title = p["title"] as? String
        rem.notes = p["notes"] as? String
        if let d = try optDate(p, "due") { rem.dueDateComponents = dueComponents(d) }
        if let pr = p["priority"] as? Int { rem.priority = pr }
        if let u = p["url"] as? String { rem.url = URL(string: u) }
        gate("eventkit-write")
        do { try store.save(rem, commit: true) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription])
        }
        emitOK(["reminder": reminderJSON(rem), "existing": false])
    case "rem complete", "rem update":
        let cals = try targetCalendars(store, .reminder, try loadTargets())
        guard let rem = store.calendarItem(withIdentifier: p["id"] as! String) as? EKReminder else {
            throw Fail(code: .notFound, error: "reminder_not_found")
        }
        let ids = Set(cals.map { $0.calendarIdentifier })
        guard ids.contains(rem.calendar?.calendarIdentifier ?? "") else { throw refused("reminder_not_in_targets") }
        // Only Shelly's own reminders (harbor URL), never the owner's or his family's.
        guard let u = rem.url?.absoluteString, isHarborURL(u) else { throw refused("reminder_not_harbor_action") }
        if r.name == "rem complete" {
            rem.isCompleted = true
        } else {
            if let t = p["title"] as? String { rem.title = t }
            if let n = p["notes"] as? String { rem.notes = n }
            if let d = try optDate(p, "due") { rem.dueDateComponents = dueComponents(d) }
            if let pr = p["priority"] as? Int { rem.priority = pr }
        }
        gate("eventkit-write")
        do { try store.save(rem, commit: true) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription])
        }
        emitOK(["reminder": reminderJSON(rem)])
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

// MARK: - Mail (AppleEvents)

let CORE_CLASS: AEEventClass = 0x636F_7265  // 'core'
let GET_DATA: AEEventID = 0x6765_7464  // 'getd'

/// Automation permission for this process -> Mail. With ask = false this never prompts.
/// noErr = granted, -1743 denied, -1744 would need consent (not determined), -600 Mail not running.
func mailPermission(ask: Bool) -> OSStatus {
    let target = NSAppleEventDescriptor(bundleIdentifier: MAIL_BUNDLE)
    return AEDeterminePermissionToAutomateTarget(target.aeDesc, CORE_CLASS, GET_DATA, ask)
}

func mailStatusString(_ s: OSStatus) -> String {
    switch s {
    case 0: return "authorized"
    case -1743: return "denied"
    case -1744: return "not_determined"
    case -600: return "app_not_running"
    default: return "error_\(s)"
    }
}

/// Starts Mail in the background if needed (Launch Services, no AppleEvent, no prompt) and waits
/// until the permission answer is no longer "not running".
func mailPermissionLaunching(ask: Bool) -> OSStatus {
    var s = mailPermission(ask: false)
    if s == -600 {
        let open = Process()
        open.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        open.arguments = ["-g", "-j", "-b", MAIL_BUNDLE]
        try? open.run()
        open.waitUntilExit()
        let deadline = Date().addingTimeInterval(10)
        while s == -600 && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.25)
            s = mailPermission(ask: false)
        }
    }
    if ask && s != 0 && s != -600 { s = mailPermission(ask: true) }
    return s
}

func requireMail() throws {
    gate("appleevents")
    let s = mailPermissionLaunching(ask: false)
    guard s == 0 else {
        throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": "mail", "status": mailStatusString(s)])
    }
}

func strList(_ a: [String]) -> NSAppleEventDescriptor {
    let l = NSAppleEventDescriptor.list()
    for (i, s) in a.enumerated() { l.insert(NSAppleEventDescriptor(string: s), at: i + 1) }
    return l
}

/// Calls an AppleScript handler with real parameters (no text pasted into script source, so a
/// subject or body can never change the script).
func callHandler(_ source: String, _ handler: String, _ args: [NSAppleEventDescriptor],
                 service: String = "mail") throws -> NSAppleEventDescriptor {
    gate("appleevents-send")
    guard let script = NSAppleScript(source: source) else { throw Fail(code: .internalError, error: "script_invalid") }
    var err: NSDictionary?
    guard script.compileAndReturnError(&err) else {
        throw Fail(code: .internalError, error: "script_compile_failed", detail: ["message": "\(err?[NSAppleScript.errorMessage] ?? "")"])
    }
    let ev = NSAppleEventDescriptor(eventClass: 0x6173_6372 /* 'ascr' */, eventID: 0x7073_6272 /* 'psbr' */,
                                    targetDescriptor: NSAppleEventDescriptor.currentProcess(),
                                    returnID: -1, transactionID: 0)
    ev.setDescriptor(NSAppleEventDescriptor(string: handler), forKeyword: 0x736E_616D /* 'snam' */)
    let list = NSAppleEventDescriptor.list()
    for (i, a) in args.enumerated() { list.insert(a, at: i + 1) }
    ev.setParam(list, forKeyword: 0x2D2D_2D2D /* '----' */)
    err = nil
    let res = script.executeAppleEvent(ev, error: &err)
    if let e = err {
        let num = (e[NSAppleScript.errorNumber] as? Int) ?? 0
        if num == -1743 || num == -1744 {
            throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": service, "status": mailStatusString(OSStatus(num))])
        }
        throw Fail(code: .failed, error: "\(service)_script_failed",
                   detail: ["number": num, "message": "\(e[NSAppleScript.errorMessage] ?? "")"])
    }
    return res
}

let MAIL_SCRIPT = """
on make_message(theSubject, theBody, toList, ccList, bccList, theSender, doSend)
    tell application id "com.apple.mail"
        -- Task 0072: the body is set LAST. With content in the creation properties and the sender
        -- set afterwards, Mail rebuilt the message for the account and sent the body as a quote
        -- (HTML blockquote, "> " on every line of the text part; seen on the mini 2026-10-28).
        -- theSender may be "Name <address>"; Mail matches the address to the account.
        set m to make new outgoing message with properties {subject:theSubject, visible:false}
        if theSender is not "" then set sender of m to theSender
        tell m
            repeat with a in toList
                make new to recipient at end of to recipients with properties {address:(contents of a)}
            end repeat
            repeat with a in ccList
                make new cc recipient at end of cc recipients with properties {address:(contents of a)}
            end repeat
            repeat with a in bccList
                make new bcc recipient at end of bcc recipients with properties {address:(contents of a)}
            end repeat
        end tell
        set content of m to theBody
        if doSend then
            if (send m) then return "sent"
            return "send_failed"
        end if
        try
            save m
            return "saved"
        on error
            return "save_unsupported"
        end try
    end tell
end make_message

on get_body(acctName, mboxName, msgId)
    tell application id "com.apple.mail"
        set m to first message of mailbox mboxName of account acctName whose id is msgId
        return {subject of m, sender of m, message id of m, content of m}
    end tell
end get_body

on get_name()
    tell application id "com.apple.mail" to return name
end get_name
"""

func mailArgs(_ m: MailPayload, send: Bool) -> [NSAppleEventDescriptor] {
    [NSAppleEventDescriptor(string: m.subject), NSAppleEventDescriptor(string: m.body), strList(m.to), strList(m.cc),
     strList(m.bcc), NSAppleEventDescriptor(string: m.from), NSAppleEventDescriptor(boolean: send)]
}

func runMail(_ r: Request) throws -> Never {
    let p = r.params
    switch r.name {
    case "mail draft":
        let m = try mailPayload(p, requireTo: false)
        try requireMail()
        let res = try callHandler(MAIL_SCRIPT, "make_message", mailArgs(m, send: false)).stringValue ?? ""
        // Best effort (Mail's draft scripting is fragile): the draft of record is the matter card.
        emitOK(["draft": res, "payload_hash": payloadHash(m)])
    case "mail send":
        let id = p["approval"] as! String
        let m = try mailPayload(p, requireTo: true)
        let hash = payloadHash(m)
        try checkApproval(id, hash: hash)  // again, in the process that sends
        try requireMail()
        try consumeApproval(id, hash: hash)
        let res = try callHandler(MAIL_SCRIPT, "make_message", mailArgs(m, send: true)).stringValue ?? ""
        guard res == "sent" else { throw Fail(code: .failed, error: "send_failed", detail: ["approval": id, "approval_consumed": true]) }
        emitOK(["sent": true, "approval": id, "payload_hash": hash])
    case "mail body":
        try requireMail()
        let res = try callHandler(MAIL_SCRIPT, "get_body", [
            NSAppleEventDescriptor(string: p["account"] as! String), NSAppleEventDescriptor(string: p["mailbox"] as! String),
            NSAppleEventDescriptor(int32: Int32(p["id"] as! String)!),
        ])
        func item(_ i: Int) -> String { res.atIndex(i)?.stringValue ?? "" }
        var body = item(4)
        let truncated = body.count > 200_000
        if truncated { body = String(body.prefix(200_000)) }
        emitOK(["subject": item(1), "sender": item(2), "message_id": item(3), "body": body, "truncated": truncated])
    default:
        try runMailAction(r)  // 1.5.0: junk, unjunk, delete, block, unblock
    }
}

// MARK: - Contacts (task 0067: add and edit with approval, never delete)

func contactsStatus() -> String {
    switch CNContactStore.authorizationStatus(for: .contacts) {
    case .authorized: return "authorized"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "not_determined"
    @unknown default: return "unknown"  // includes "limited": not enough for Shelly's edits
    }
}

/// Status first (cannot prompt); the store is created only when access is already granted.
func requireContacts() throws -> CNContactStore {
    gate("contacts")
    let s = contactsStatus()
    guard s == "authorized" else {
        throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": "contacts", "status": s])
    }
    return CNContactStore()
}

let CONTACT_KEYS: [CNKeyDescriptor] = [
    CNContactGivenNameKey, CNContactFamilyNameKey, CNContactOrganizationNameKey, CNContactEmailAddressesKey,
    CNContactPhoneNumbersKey, CNContactPostalAddressesKey, CNContactBirthdayKey,
].map { $0 as CNKeyDescriptor }

// Short label names <-> the Contacts framework's label constants. Any other label is kept as is
// (a custom label such as "Abuela" round-trips unchanged).
let LABELS: [(String, String)] = [
    ("home", CNLabelHome), ("work", CNLabelWork), ("school", CNLabelSchool), ("other", CNLabelOther),
    ("icloud", CNLabelEmailiCloud), ("mobile", CNLabelPhoneNumberMobile), ("iphone", CNLabelPhoneNumberiPhone),
    ("main", CNLabelPhoneNumberMain), ("home_fax", CNLabelPhoneNumberHomeFax), ("work_fax", CNLabelPhoneNumberWorkFax),
    ("pager", CNLabelPhoneNumberPager),
]

func labelName(_ raw: String?) -> String {
    guard let r = raw, !r.isEmpty else { return "other" }
    return LABELS.first { $0.1 == r }?.0 ?? r
}

func labelRaw(_ name: String) -> String { LABELS.first { $0.0 == name }?.1 ?? name }

func birthdayString(_ c: DateComponents?) -> String {
    guard let c = c, let m = c.month, let d = c.day, m != NSDateComponentUndefined, d != NSDateComponentUndefined else { return "" }
    if let y = c.year, y != NSDateComponentUndefined { return String(format: "%04d-%02d-%02d", y, m, d) }
    return String(format: "--%02d-%02d", m, d)
}

/// The contact as the helper sees it: all seven keys, the shape `contacts get` prints and the
/// modification stamp hashes.
func contactRecord(_ c: CNContact) -> [String: Any] {
    [
        "given_name": c.givenName, "family_name": c.familyName, "organization": c.organizationName,
        "emails": c.emailAddresses.map { ["label": labelName($0.label), "value": $0.value as String] },
        "phones": c.phoneNumbers.map { ["label": labelName($0.label), "value": $0.value.stringValue] },
        "postal_addresses": c.postalAddresses.map { a -> [String: Any] in
            let v = a.value
            return ["label": labelName(a.label), "street": v.street, "city": v.city, "state": v.state,
                    "postal_code": v.postalCode, "country": v.country]
        },
        "birthday": birthdayString(c.birthday),
    ]
}

func contactStamp(_ c: CNContact) -> String { sha256Hex(canonicalJSON(contactRecord(c))) }

func contactJSON(_ c: CNContact) -> [String: Any] {
    ["id": c.identifier, "modified": contactStamp(c), "contact": contactRecord(c)]
}

/// Writes only the fields present in `f` (a list replaces the whole list).
func applyContactFields(_ m: CNMutableContact, _ f: [String: Any]) {
    if let v = f["given_name"] as? String { m.givenName = v }
    if let v = f["family_name"] as? String { m.familyName = v }
    if let v = f["organization"] as? String { m.organizationName = v }
    if let v = f["birthday"] as? String {
        if let (y, mo, d) = parseBirthday(v) {
            var c = DateComponents()
            c.year = y
            c.month = mo
            c.day = d
            m.birthday = c
        } else {
            m.birthday = nil  // "" clears it (anything else was refused in validate)
        }
    }
    if let l = f["emails"] as? [[String: Any]] {
        m.emailAddresses = l.map { CNLabeledValue(label: labelRaw($0["label"] as! String), value: ($0["value"] as! String) as NSString) }
    }
    if let l = f["phones"] as? [[String: Any]] {
        m.phoneNumbers = l.map {
            CNLabeledValue(label: labelRaw($0["label"] as! String), value: CNPhoneNumber(stringValue: $0["value"] as! String))
        }
    }
    if let l = f["postal_addresses"] as? [[String: Any]] {
        m.postalAddresses = l.map { d in
            let a = CNMutablePostalAddress()
            a.street = d["street"] as? String ?? ""
            a.city = d["city"] as? String ?? ""
            a.state = d["state"] as? String ?? ""
            a.postalCode = d["postal_code"] as? String ?? ""
            a.country = d["country"] as? String ?? ""
            return CNLabeledValue(label: labelRaw(d["label"] as! String), value: a as CNPostalAddress)
        }
    }
}

/// The default container (where new contacts go). It must be a synced (CardDAV, i.e. iCloud)
/// container: a local "On My Mac" default is refused, so a contact never lands off the phone.
func defaultContainer(_ store: CNContactStore) throws -> CNContainer {
    let id = store.defaultContainerIdentifier()
    let cs = (try? store.containers(matching: CNContainer.predicateForContainers(withIdentifiers: [id]))) ?? []
    guard let c = cs.first else { throw Fail(code: .notFound, error: "default_container_missing") }
    guard c.type == .cardDAV else {
        throw refused("default_container_not_icloud", ["container": c.name, "type": c.type.rawValue])
    }
    return c
}

func fetchContacts(_ store: CNContactStore, _ pred: NSPredicate) throws -> [CNContact] {
    let req = CNContactFetchRequest(keysToFetch: CONTACT_KEYS)
    req.predicate = pred
    req.unifyResults = false  // the contact itself, never a merged view of linked cards
    var out: [CNContact] = []
    do { try store.enumerateContacts(with: req) { c, _ in out.append(c) } } catch {
        throw Fail(code: .failed, error: "contacts_fetch_failed", detail: ["message": error.localizedDescription])
    }
    return out
}

/// One contact by id, only from the default container. Missing: 6; elsewhere: refused.
func contactInDefault(_ store: CNContactStore, _ id: String, _ container: CNContainer) throws -> CNContact {
    guard let c = try fetchContacts(store, CNContact.predicateForContacts(withIdentifiers: [id])).first else {
        throw Fail(code: .notFound, error: "contact_not_found", detail: ["id": id])
    }
    let owner = (try? store.containers(matching: CNContainer.predicateForContainerOfContact(withIdentifier: id)))?.first
    guard owner?.identifier == container.identifier else {
        throw refused("contact_not_in_default_container", ["id": id, "container": owner?.name ?? ""])
    }
    return c
}

func folded(_ s: String) -> String { s.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: nil) }

func runContacts(_ r: Request) throws -> Never {
    let p = r.params
    let store = try requireContacts()
    let container = try defaultContainer(store)
    switch r.name {
    case "contacts get":
        emitOK(contactJSON(try contactInDefault(store, p["id"] as! String, container)))
    case "contacts find":
        // Name, organization or email contains the text (case and accents ignored), default
        // container only, at most 20.
        let q = folded((p["name"] as! String).trimmingCharacters(in: .whitespaces))
        let all = try fetchContacts(store, CNContact.predicateForContactsInContainer(withIdentifier: container.identifier))
        let hits = all.filter { c in
            let hay = [c.givenName + " " + c.familyName, c.familyName + " " + c.givenName, c.organizationName]
                + c.emailAddresses.map { $0.value as String }
            return hay.contains { folded($0).contains(q) }
        }
        emitOK(["contacts": hits.prefix(20).map(contactJSON), "truncated": hits.count > 20])
    case "contacts add":
        let ap = p["approval"] as! String
        let f = try contactAddFields(p)
        let hash = contactAddHash(f)
        try checkApproval(ap, hash: hash, action: CONTACT_ADD)  // again, in the process that writes
        let m = CNMutableContact()
        applyContactFields(m, f)
        try consumeApproval(ap, hash: hash)
        let save = CNSaveRequest()
        save.add(m, toContainerWithIdentifier: container.identifier)
        gate("contacts-write")
        do { try store.execute(save) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription, "approval_consumed": true])
        }
        emitOK(["added": true, "approval": ap, "payload_hash": hash, "id": m.identifier, "container": container.name])
    case "contacts update":
        let ap = p["approval"] as! String
        let u = try contactUpdateParts(p)
        let hash = contactUpdateHash(id: u.id, modified: u.modified, changes: u.changes)
        try checkApproval(ap, hash: hash, action: CONTACT_UPDATE)
        let c = try contactInDefault(store, u.id, container)
        // The approval was for the contact as it was then: any change since = a new approval.
        guard contactStamp(c) == u.modified else {
            throw refused("contact_changed", ["id": u.id, "modified": contactStamp(c)])
        }
        guard let m = c.mutableCopy() as? CNMutableContact else { throw Fail(code: .internalError, error: "internal") }
        applyContactFields(m, u.changes)
        try consumeApproval(ap, hash: hash)
        let save = CNSaveRequest()
        save.update(m)
        gate("contacts-write")
        do { try store.execute(save) } catch {
            throw Fail(code: .failed, error: "save_failed", detail: ["message": error.localizedDescription, "approval_consumed": true])
        }
        emitOK(["updated": true, "approval": ap, "payload_hash": hash, "id": u.id])
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

// MARK: - status and setup

func runStatus() -> Never {
    gate("eventkit")
    let cal = ekStatus(.event), rem = ekStatus(.reminder)
    gate("appleevents")
    let mail = mailStatusString(mailPermission(ask: false))  // does not launch Mail
    let messages = mailStatusString(messagesPermission(ask: false))  // 1.5.0; does not launch Messages
    gate("contacts")
    let contacts = contactsStatus()
    var out: [String: Any] = ["calendars": cal, "reminders": rem, "mail": mail, "contacts": contacts, "messages": messages, "version": VERSION,
                              "disclaimed": ProcessInfo.processInfo.environment["HARBOR_MAC_DISCLAIMED"] == "1"]
    out["smtp"] = smtpStatus()  // 1.3.0: ready | not_set_up | locked (rebuilt helper: re-run setup smtp)
    if contacts == "authorized" {  // only then may the store be touched without a prompt
        let store = CNContactStore()
        let id = store.defaultContainerIdentifier()
        if let c = (try? store.containers(matching: CNContainer.predicateForContainers(withIdentifiers: [id])))?.first {
            out["contacts_container"] = ["name": c.name, "cardDAV": c.type == .cardDAV]
        }
    }
    emitOK(out)
}

/// The only code path that may show a permission dialog (setup flag checked in validate()).
func runSetup(_ r: Request) throws -> Never {
    switch r.name {
    case "setup calendars", "setup reminders":
        let t: EKEntityType = r.name == "setup calendars" ? .event : .reminder
        gate("eventkit")
        let store = EKEventStore()
        let sem = DispatchSemaphore(value: 0)
        var granted = false
        var message = ""
        let done: (Bool, Error?) -> Void = { g, e in
            granted = g
            message = e?.localizedDescription ?? ""
            sem.signal()
        }
        if t == .event { store.requestFullAccessToEvents(completion: done) } else { store.requestFullAccessToReminders(completion: done) }
        sem.wait()  // bounded by the watchdog (120 s for setup)
        emitOK(["service": t == .event ? "calendars" : "reminders", "granted": granted, "status": ekStatus(t), "message": message])
    case "setup contacts":
        gate("contacts")
        let store = CNContactStore()
        let sem = DispatchSemaphore(value: 0)
        var granted = false
        var message = ""
        store.requestAccess(for: .contacts) { g, e in
            granted = g
            message = e?.localizedDescription ?? ""
            sem.signal()
        }
        sem.wait()  // bounded by the watchdog (120 s for setup)
        emitOK(["service": "contacts", "granted": granted, "status": contactsStatus(), "message": message])
    case "setup mail":
        gate("appleevents")
        let s = mailPermissionLaunching(ask: true)
        guard s == 0 else {
            throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": "mail", "status": mailStatusString(s)])
        }
        let name = try callHandler(MAIL_SCRIPT, "get_name", []).stringValue ?? ""  // one harmless AppleEvent
        emitOK(["service": "mail", "granted": true, "status": "authorized", "app": name])
    case "setup messages":
        try runSetupMessages()
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

func helpText() -> [String] {
    [
        "harbor-mac version | help | status",
        "harbor-mac cal calendars | events --from D --to D [--calendar C | --target default|family]",
        "harbor-mac cal create --title T --start D --end D --url harbor://action/K [--target default|family] [--all-day] [--location L] [--notes N] [--alarms M,M]",
        "harbor-mac cal update (--id I | --url U) [--title T] [--start D] [--end D] [--all-day] [--location L] [--notes N]",
        "harbor-mac cal delete --url harbor://action/K [--id I]",
        "harbor-mac rem lists | list (--list L | --target default|family|<slug>) [--include-completed]",
        "harbor-mac rem create --title T --url harbor://action/K [--target default|family|<slug>] [--notes N] [--due D] [--priority 0-9]",
        "harbor-mac rem complete --id I | update --id I [--title T] [--notes N] [--due D] [--priority P]",
        "harbor-mac mail draft | hash | send --approval A [--check-only]  (to, cc, bcc, subject, body, from; JSON with --input -)",
        "harbor-mac mail body --id N --account A --mailbox INBOX|Shelly",
        "harbor-mac contacts get --id I | find --name Q | hash  (fields on stdin; hash with id + modified = update)",
        "harbor-mac contacts add --approval A [--check-only] | update --id I --approval A [--check-only]  (JSON on stdin with --input -; never delete)",
        "harbor-mac mail send-html --approval A [--check-only] | render-html | check-smtp  (formatted email over iCloud SMTP; JSON with --input -)",
        "harbor-mac mail junk | unjunk --message-id ID [--account A]   (to the account's Junk / back to its Inbox)",
        "harbor-mac mail delete --message-id ID [--account A] --approval A [--check-only]   (to Trash; approval mail.delete)",
        "harbor-mac mail block --address A [--account A] | unblock --address A   (Mail rule \"Agent Harbor block: <address>\")",
        "harbor-mac mail action-hash --action junk|unjunk|delete|block|unblock (--message-id ID [--account A] | --address A)",
        "harbor-mac messages status | hash --input - | send --approval A [--check-only] --input -   (to, chat, service, body)",
        "harbor-mac setup calendars | reminders | mail | contacts | smtp [--password-stdin] | messages   (needs a fresh setup flag; smtp prompts on a TTY)",
        "Writes only to the targets in ~/agent-harbor/config/harbor-mac-targets.json (iCloud, by role). Exit: 0 ok, 2 usage, 3 not authorized, 4 refused, 5 timeout, 6 not found, 7 failed.",
    ]
}

// MARK: - Main

func main() -> Never {
    let argv = Array(CommandLine.arguments.dropFirst())
    var timeout = argv.first == "setup" ? SETUP_TIMEOUT_S : DEFAULT_TIMEOUT_S
    if argv.count >= 2 && argv[0] == "mail" && (argv[1] == "send-html" || argv[1] == "check-smtp") { timeout = SMTP_TIMEOUT_S }
    if argv.count >= 2 && ACTION_TIMEOUT_COMMANDS.contains(argv[0] + " " + argv[1]) { timeout = ACTION_TIMEOUT_S }
    if let t = testEnv("HARBOR_MAC_TIMEOUT_S"), let v = Double(t), v > 0 { timeout = v }
    // The watchdog starts before anything else, reading stdin included. A parent that re-launches
    // itself waits a little longer than its child, so the child reports its own timeout.
    let disclaimed = ProcessInfo.processInfo.environment["HARBOR_MAC_DISCLAIMED"] == "1"
    startWatchdog(disclaimed ? timeout : timeout + 3)
    do {
        let r = try parseRequest(argv)
        gParams = r.params
        #if HARBOR_MAC_TESTING
            if r.name == "_sleep" {
                Thread.sleep(forTimeInterval: r.params["seconds"] as? Double ?? 1)
                emitOK(["slept": true])
            }
        #endif
        let needsFramework = try validate(r)
        if !needsFramework {
            switch r.name {
            case "version": emitOK(["version": VERSION, "bundle_id": BUNDLE_ID, "build": BUILD_KIND])
            case "help": emitOK(["usage": helpText()])
            case "mail hash": emitOK(["payload_hash": payloadHash(try mailPayload(r.params, requireTo: false))])
            case "mail send", "contacts add", "contacts update":
                emitOK(["approval": r.params["approval"] as! String, "valid": true, "check_only": true])
            case "mail send-html":
                emitOK(["approval": r.params["approval"] as! String, "valid": true, "check_only": true,
                        "payload_hash": htmlPayloadHash(try htmlPayload(r.params))])
            case "mail render-html": try renderOnly(r)
            case "contacts hash":
                let p = r.params
                if p["id"] != nil || p["modified"] != nil {
                    let u = try contactUpdateParts(p)
                    emitOK(["action": CONTACT_UPDATE, "payload_hash": contactUpdateHash(id: u.id, modified: u.modified, changes: u.changes)])
                }
                emitOK(["action": CONTACT_ADD, "payload_hash": contactAddHash(try contactAddFields(p))])
            default: try runActionsPure(r)  // 1.5.0 hashes and --check-only
            }
        }
        // The SMTP commands touch no TCC-protected framework (Keychain and curl only): no re-launch.
        if SMTP_COMMANDS.contains(r.name) { try runSMTP(r) }
        // Everything below may touch TCC-protected frameworks: first become our own
        // responsible process, unless we already are.
        let skip = ProcessInfo.processInfo.environment["HARBOR_MAC_SKIP_DISCLAIM"] == "1"
        if !disclaimed && !skip { relaunchDisclaimed(r.stdinData, timeout: timeout) }
        switch r.name.split(separator: " ").first.map(String.init) ?? "" {
        case "status": runStatus()
        case "cal": try runCal(r)
        case "rem": try runRem(r)
        case "mail": try runMail(r)
        case "contacts": try runContacts(r)
        case "messages": try runMessages(r)
        case "setup": try runSetup(r)
        default: throw usage("unknown command `\(r.name)`")
        }
    } catch let f as Fail {
        emitFail(f)
    } catch {
        emitFail(Fail(code: .internalError, error: "internal", detail: ["message": "\(error)"]))
    }
}

main()
