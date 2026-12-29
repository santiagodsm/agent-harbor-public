// actions.swift: harbor-mac 1.5.0 (task 0104 H1, NIGHT_HANDOFF_2026-10-29 items 2 and 3,
// the design notes). Mail actions and text messages, as fixed AppleScript
// handlers called with parameters (no caller text ever becomes script source):
//
//   harbor-mac mail junk   --message-id ID [--account A]          move to that account's Junk
//   harbor-mac mail unjunk --message-id ID [--account A]          move from Junk back to the Inbox
//   harbor-mac mail delete --message-id ID [--account A] --approval X [--check-only]
//                                                                 move to Trash; approval mail.delete
//   harbor-mac mail block   --address A [--account A]             Mail rule "Agent Harbor block: <a>"
//   harbor-mac mail unblock --address A                           removes exactly that rule
//   harbor-mac mail action-hash --action junk|unjunk|delete|block|unblock (--message-id ID [--account A] | --address A)
//   harbor-mac messages status | hash --input - | send --approval X [--check-only] --input -
//   harbor-mac setup messages                                     only with a fresh setup flag
//
// Payload hashes (shared contract with src/agent_harbor/harbor_mac.py; sha256 of the canonical
// JSON, same encoder as mail send):
//   mail.junk / mail.unjunk / mail.delete  {"action", "message_id", "account"}
//   mail.block / mail.unblock              {"action", "address"}
//   messages.send                          {"action", "to", "chat", "service", "body"}
// A Message-ID is printable ASCII without spaces, 1-995 characters; one surrounding pair of angle
// brackets is removed first (Mail's `message id` has none). The block address is lowercased.
// Text lengths are counted in Unicode scalars (Python len()), so both sides agree on emoji.
//
// Safety: `mail delete` and `messages send` check an approved, unexpired, unused, hash-equal
// approval (actions mail.delete / messages.send) before any framework call, check it again in the
// process that acts, burn it in the helper's ledger (O_EXCL), and only then call Mail / Messages.
// junk, unjunk, block and unblock are reversible and need no approval (autonomy tell + [Undo] on
// the Python side). Every input check runs before any framework call (test gate exit 9).

import CoreServices
import Foundation

let MESSAGES_BUNDLE = "com.apple.MobileSMS"
let MAIL_DELETE = "mail.delete"
let MESSAGES_SEND = "messages.send"
let ACTION_TIMEOUT_S = 25.0  // a Mail `whose` search over a big mailbox; the Python caller waits 30 s
let BLOCK_RULE_PREFIX = "Agent Harbor block: "
let MESSAGES_SERVICES = ["iMessage", "SMS", "RCS"]
let MAX_TEXT_BODY = 1000
let MAX_MESSAGE_ID = 995
let MAX_ACCOUNT_NAME = 100

let MAIL_MOVE_COMMANDS: [String: String] = ["mail junk": "mail.junk", "mail unjunk": "mail.unjunk", "mail delete": MAIL_DELETE]
let MAIL_BLOCK_COMMANDS: [String: String] = ["mail block": "mail.block", "mail unblock": "mail.unblock"]
let ACTION_SHORT: [String: String] = [
    "junk": "mail.junk", "unjunk": "mail.unjunk", "delete": MAIL_DELETE, "block": "mail.block", "unblock": "mail.unblock",
]
/// Commands new in 1.5.0 that get the longer action timeout.
let ACTION_TIMEOUT_COMMANDS: Set<String> = ["mail junk", "mail unjunk", "mail delete", "mail block", "mail unblock", "messages send"]

// MARK: - Pure checks (identical rules in agent_harbor.harbor_mac)

/// The Message-ID as Mail stores it, or nil when it is not a plausible one.
func normalizedMessageID(_ raw: String) -> String? {
    var u = Array(raw.unicodeScalars)
    if u.count >= 2 && u.first == "<" && u.last == ">" { u = Array(u[1..<(u.count - 1)]) }
    guard (1...MAX_MESSAGE_ID).contains(u.count) else { return nil }
    guard u.allSatisfy({ $0.value >= 0x21 && $0.value <= 0x7E && $0 != "<" && $0 != ">" }) else { return nil }
    var s = String.UnicodeScalarView()
    s.append(contentsOf: u)
    return String(s)
}

/// An optional Mail account name: at most 100 scalars, no control characters or line separators.
func accountName(_ p: [String: Any]) throws -> String {
    guard let v = p["account"] else { return "" }
    guard let s = v as? String else { throw usage("--account must be a string") }
    guard s.unicodeScalars.count <= MAX_ACCOUNT_NAME else { throw usage("--account is longer than \(MAX_ACCOUNT_NAME) characters") }
    // U+2028 / U+2029 too: the name is echoed in the one-line JSON answer, and Python's
    // splitlines() would cut that line in two.
    if hasControl(s, allowNewlines: false) || s.unicodeScalars.contains(where: { $0.value == 0x2028 || $0.value == 0x2029 }) {
        throw usage("--account contains control characters or line separators")
    }
    return s
}

struct MailMove {
    let action: String, messageID: String, account: String
    var canonicalObject: [String: Any] { ["action": action, "message_id": messageID, "account": account] }
    var hash: String { sha256Hex(canonicalJSON(canonicalObject)) }
}

func mailMove(_ p: [String: Any], action: String) throws -> MailMove {
    guard let raw = p["message-id"] as? String else { throw usage("--message-id is required") }
    guard let id = normalizedMessageID(raw) else {
        throw usage("--message-id must be a Message-ID (1-995 printable ASCII characters, no spaces or angle brackets inside)")
    }
    return MailMove(action: action, messageID: id, account: try accountName(p))
}

struct MailBlock {
    let action: String, address: String
    var canonicalObject: [String: Any] { ["action": action, "address": address] }
    var hash: String { sha256Hex(canonicalJSON(canonicalObject)) }
    var ruleName: String { BLOCK_RULE_PREFIX + address }
}

func mailBlock(_ p: [String: Any], action: String) throws -> MailBlock {
    guard let raw = p["address"] as? String else { throw usage("--address is required") }
    let a = raw.lowercased()
    guard isEmail(a) else { throw usage("--address is not an email address") }
    return MailBlock(action: action, address: a)
}

/// E.164: "+", a non-zero digit, then 7-14 more digits (8-15 in all). Short codes never match.
func isE164(_ s: String) -> Bool {
    let u = Array(s.unicodeScalars)
    guard u.count >= 9, u.count <= 16, u[0] == "+" else { return false }
    guard u[1] >= "1" && u[1] <= "9" else { return false }
    return u.dropFirst().allSatisfy { $0 >= "0" && $0 <= "9" }
}

/// A short code (bank codes, carrier services): only digits, optionally separated by spaces or
/// hyphens, at most 8 digits, no leading "+".
func isShortCode(_ s: String) -> Bool {
    let u = Array(s.unicodeScalars)
    guard !u.isEmpty, u.allSatisfy({ ($0 >= "0" && $0 <= "9") || $0 == " " || $0 == "-" }) else { return false }
    let digits = u.filter { $0 >= "0" && $0 <= "9" }.count
    return digits >= 1 && digits <= 8
}

/// A group chat guid as chat.db stores it: "<service or any>;+;<id>", id of [A-Za-z0-9._-]{1,128}.
func isGroupChat(_ s: String) -> Bool {
    for prefix in ["iMessage;+;", "SMS;+;", "RCS;+;", "any;+;"] where s.hasPrefix(prefix) {
        let rest = Array(s.unicodeScalars.dropFirst(prefix.unicodeScalars.count))
        guard (1...128).contains(rest.count) else { return false }
        return rest.allSatisfy { u in
            (u >= "a" && u <= "z") || (u >= "A" && u <= "Z") || (u >= "0" && u <= "9") || u == "." || u == "_" || u == "-"
        }
    }
    return false
}

struct TextPayload {
    let to: String, chat: String, service: String, body: String
    var canonicalObject: [String: Any] { ["action": MESSAGES_SEND, "to": to, "chat": chat, "service": service, "body": body] }
    var hash: String { sha256Hex(canonicalJSON(canonicalObject)) }
}

func optString(_ p: [String: Any], _ key: String) throws -> String {
    guard let v = p[key] else { return "" }
    guard let s = v as? String else { throw usage("`\(key)` must be a string") }
    return s
}

func textPayload(_ p: [String: Any]) throws -> TextPayload {
    let to = try optString(p, "to"), chat = try optString(p, "chat")
    let service = try optString(p, "service")
    guard p["body"] != nil else { throw usage("`body` is required") }
    let body = try optString(p, "body")
    guard to.isEmpty != chat.isEmpty else { throw usage("exactly one of `to` and `chat`") }
    if !to.isEmpty {
        if isShortCode(to) { throw refused("recipient_short_code", ["to": to]) }
        guard isE164(to) || isEmail(to) else { throw usage("`to` must be an E.164 number (+ and 8-15 digits) or an email address") }
    } else {
        guard isGroupChat(chat) else { throw usage("`chat` must be a group chat guid (<service>;+;<id>)") }
    }
    guard MESSAGES_SERVICES.contains(service) else { throw usage("`service` must be iMessage, SMS or RCS") }
    let n = body.unicodeScalars.count
    guard n <= MAX_TEXT_BODY else { throw refused("body_too_long", ["max": MAX_TEXT_BODY, "length": n]) }
    guard !body.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw usage("`body` is empty") }
    for u in body.unicodeScalars where (u.value < 0x20 && u != "\n") || u.value == 0x7F {
        throw usage("`body` contains control characters (only new lines are allowed)")
    }
    return TextPayload(to: to, chat: chat, service: service, body: body)
}

func approvalID(_ p: [String: Any]) throws -> String {
    guard let id = p["approval"] as? String else { throw usage("--approval <id> is required") }
    guard isToken(id, max: 64) else { throw usage("--approval must be 1-64 of [A-Za-z0-9_-]") }
    return id
}

// MARK: - Validation (called from validate() in main.swift; pure, before any framework)

func validateActions(_ r: Request) throws -> Bool {
    let p = r.params
    switch r.name {
    case "mail action-hash":
        _ = try actionHash(p)
        return false
    case "mail junk", "mail unjunk":
        _ = try mailMove(p, action: MAIL_MOVE_COMMANDS[r.name]!)
        return true
    case "mail delete":
        let id = try approvalID(p)
        let m = try mailMove(p, action: MAIL_DELETE)
        try checkApproval(id, hash: m.hash, action: MAIL_DELETE)
        return !(p["check-only"] as? Bool ?? false)
    case "mail block", "mail unblock":
        _ = try mailBlock(p, action: MAIL_BLOCK_COMMANDS[r.name]!)
        if r.name == "mail block" { _ = try accountName(p) }
        return true
    case "messages hash":
        _ = try textPayload(p)
        return false
    case "messages status":
        return true
    case "messages send":
        let id = try approvalID(p)
        let t = try textPayload(p)
        try checkApproval(id, hash: t.hash, action: MESSAGES_SEND)
        return !(p["check-only"] as? Bool ?? false)
    case "setup messages":
        try checkSetupFlag()
        return true
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

func actionHash(_ p: [String: Any]) throws -> [String: Any] {
    guard let raw = p["action"] as? String else { throw usage("--action is required") }
    guard let action = ACTION_SHORT[raw] ?? (ACTION_SHORT.values.contains(raw) ? raw : nil) else {
        throw usage("--action must be junk, unjunk, delete, block or unblock")
    }
    if action == "mail.block" || action == "mail.unblock" {
        guard p["message-id"] == nil, p["account"] == nil else { throw usage("block / unblock take --address only") }
        let b = try mailBlock(p, action: action)
        return ["action": action, "address": b.address, "rule_name": b.ruleName, "payload_hash": b.hash]
    }
    guard p["address"] == nil else { throw usage("junk / unjunk / delete take --message-id [--account]") }
    let m = try mailMove(p, action: action)
    return ["action": action, "message_id": m.messageID, "account": m.account, "payload_hash": m.hash]
}

/// The commands that need no framework (hashes and --check-only).
func runActionsPure(_ r: Request) throws -> Never {
    let p = r.params
    switch r.name {
    case "mail action-hash": emitOK(try actionHash(p))
    case "messages hash":
        emitOK(["action": MESSAGES_SEND, "payload_hash": try textPayload(p).hash])
    case "mail delete":
        emitOK(["approval": p["approval"] as! String, "valid": true, "check_only": true,
                "payload_hash": try mailMove(p, action: MAIL_DELETE).hash])
    case "messages send":
        emitOK(["approval": p["approval"] as! String, "valid": true, "check_only": true, "payload_hash": try textPayload(p).hash])
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

// MARK: - Mail actions (AppleEvents to Mail, fixed handlers)

let MAIL_ACTIONS_SCRIPT = """
on inbox_names()
    return {"INBOX", "Inbox"}
end inbox_names

on junk_names()
    return {"Junk", "Spam", "[Gmail]/Spam", "Junk E-mail", "Junk Email", "Bulk Mail"}
end junk_names

on trash_names()
    return {"Trash", "Deleted Messages", "[Gmail]/Trash", "[Gmail]/Bin", "Deleted Items", "Bin"}
end trash_names

on box_named(acct, names)
    tell application id "com.apple.mail"
        repeat with nm in names
            try
                set mb to mailbox (contents of nm) of acct
                get name of mb
                return mb
            end try
        end repeat
    end tell
    return missing value
end box_named

on box_of_kind(acct, kind)
    if kind is "inbox" then return my box_named(acct, my inbox_names())
    if kind is "junk" then return my box_named(acct, my junk_names())
    return my box_named(acct, my trash_names())
end box_of_kind

on accounts_for(acctName)
    tell application id "com.apple.mail"
        considering case
            if acctName is "" then return every account whose enabled is true
            return every account whose name is acctName
        end considering
    end tell
end accounts_for

-- {message, kind, account, mailbox} of the first match, or missing value
on find_message(theID, acctName, kinds)
    tell application id "com.apple.mail"
        repeat with k in kinds
            repeat with a in my accounts_for(acctName)
                set mb to my box_of_kind(contents of a, contents of k)
                if mb is not missing value then
                    try
                        set found to (messages of mb whose message id is theID)
                        if (count of found) > 0 then return {item 1 of found, contents of k, contents of a, mb}
                    end try
                end if
            end repeat
        end repeat
    end tell
    return missing value
end find_message

-- action: "junk" (inbox -> junk), "unjunk" (junk -> inbox), "delete" (inbox or junk -> trash)
-- returns {outcome, account name, from mailbox, to mailbox}
on move_message(action, theID, acctName)
    if action is "junk" then
        set kinds to {"inbox"}
        set destKind to "junk"
    else if action is "unjunk" then
        set kinds to {"junk"}
        set destKind to "inbox"
    else
        set kinds to {"inbox", "junk"}
        set destKind to "trash"
    end if
    set hit to my find_message(theID, acctName, kinds)
    if hit is missing value then
        if action is not "delete" then
            if my find_message(theID, acctName, {destKind}) is not missing value then return {"already", "", "", ""}
        end if
        return {"not_found", "", "", ""}
    end if
    set m to item 1 of hit
    set acct to item 3 of hit
    set fromBox to item 4 of hit
    tell application id "com.apple.mail"
        set acctLabel to name of acct
        set fromLabel to name of fromBox
        set dest to my box_of_kind(acct, destKind)
        if dest is missing value then return {"no_target_mailbox", acctLabel, fromLabel, ""}
        move m to dest
        set destLabel to name of dest
        -- best effort: train Mail's own junk filter on the moved copy
        if action is not "delete" then
            try
                set moved to (messages of dest whose message id is theID)
                if (count of moved) > 0 then set junk mail status of (item 1 of moved) to (action is "junk")
            end try
        end if
        return {"moved", acctLabel, fromLabel, destLabel}
    end tell
end move_message

-- One rule per address, exactly named; From is the address (bare, or "<address>" after a name)
-- -> move to Junk, mark read, stop. Returns {outcome, junk mailbox name}.
on block_sender(theAddress, ruleName, acctName)
    tell application id "com.apple.mail"
        considering case
            if (count of (every rule whose name is ruleName)) > 0 then return {"already", ""}
        end considering
        set dest to missing value
        repeat with a in my accounts_for(acctName)
            set dest to my box_of_kind(contents of a, "junk")
            if dest is not missing value then exit repeat
        end repeat
        if dest is missing value then return {"no_target_mailbox", ""}
        set r to make new rule at end of rules with properties {name:ruleName, enabled:false, all conditions must be met:false}
        tell r
            make new rule condition at end of rule conditions with properties {rule type:from header, qualifier:equal to value, expression:theAddress}
            make new rule condition at end of rule conditions with properties {rule type:from header, qualifier:does contain value, expression:("<" & theAddress & ">")}
        end tell
        set should move message of r to true
        set move message of r to dest
        set mark read of r to true
        set stop evaluating rules of r to true
        set enabled of r to true
        return {"created", name of dest}
    end tell
end block_sender

-- Removes only the rule with exactly this name; returns how many were removed.
on unblock_sender(ruleName)
    tell application id "com.apple.mail"
        considering case
            set n to count of (every rule whose name is ruleName)
            if n > 0 then delete (every rule whose name is ruleName)
        end considering
        return n
    end tell
end unblock_sender
"""

func runMailAction(_ r: Request) throws -> Never {
    let p = r.params
    switch r.name {
    case "mail junk", "mail unjunk", "mail delete":
        let action = MAIL_MOVE_COMMANDS[r.name]!
        let m = try mailMove(p, action: action)
        var approval: String?
        if action == MAIL_DELETE {
            let id = p["approval"] as! String
            try checkApproval(id, hash: m.hash, action: MAIL_DELETE)  // again, in the process that acts
            approval = id
        }
        try requireMail()
        if let id = approval { try consumeApproval(id, hash: m.hash) }
        let short = String(action.dropFirst("mail.".count))
        let res: NSAppleEventDescriptor
        do {
            res = try callHandler(MAIL_ACTIONS_SCRIPT, "move_message", [
                NSAppleEventDescriptor(string: short), NSAppleEventDescriptor(string: m.messageID),
                NSAppleEventDescriptor(string: m.account),
            ])
        } catch var f as Fail {
            if let id = approval { f.detail["approval"] = id; f.detail["approval_consumed"] = true }
            throw f
        }
        func item(_ i: Int) -> String { res.atIndex(i)?.stringValue ?? "" }
        var out: [String: Any] = ["action": action, "message_id": m.messageID, "payload_hash": m.hash, "outcome": item(1),
                                  "account": item(2), "from_mailbox": item(3), "to_mailbox": item(4)]
        if let id = approval { out["approval"] = id; out["approval_consumed"] = true }
        switch item(1) {
        case "moved": out["moved"] = true; emitOK(out)
        case "already": out["moved"] = false; out["already"] = true; emitOK(out)
        case "not_found": throw Fail(code: .notFound, error: "message_not_found", detail: out)
        case "no_target_mailbox": throw Fail(code: .failed, error: "no_target_mailbox", detail: out)
        default: throw Fail(code: .failed, error: "mail_action_failed", detail: out)
        }
    case "mail block":
        let b = try mailBlock(p, action: "mail.block")
        let acct = try accountName(p)
        try requireMail()
        let res = try callHandler(MAIL_ACTIONS_SCRIPT, "block_sender", [
            NSAppleEventDescriptor(string: b.address), NSAppleEventDescriptor(string: b.ruleName),
            NSAppleEventDescriptor(string: acct),
        ])
        let outcome = res.atIndex(1)?.stringValue ?? ""
        var out: [String: Any] = ["action": b.action, "address": b.address, "rule_name": b.ruleName, "payload_hash": b.hash,
                                  "outcome": outcome, "junk_mailbox": res.atIndex(2)?.stringValue ?? ""]
        switch outcome {
        case "created": out["created"] = true; emitOK(out)
        case "already": out["created"] = false; out["already"] = true; emitOK(out)
        case "no_target_mailbox": throw Fail(code: .failed, error: "no_target_mailbox", detail: out)
        default: throw Fail(code: .failed, error: "mail_action_failed", detail: out)
        }
    case "mail unblock":
        let b = try mailBlock(p, action: "mail.unblock")
        try requireMail()
        let res = try callHandler(MAIL_ACTIONS_SCRIPT, "unblock_sender", [NSAppleEventDescriptor(string: b.ruleName)])
        emitOK(["action": b.action, "address": b.address, "rule_name": b.ruleName, "payload_hash": b.hash,
                "removed": Int(res.int32Value)])
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

// MARK: - Messages (AppleEvents to Messages, fixed handlers)

/// Automation permission for this process -> Messages. With ask = false this never prompts.
func messagesPermission(ask: Bool) -> OSStatus {
    let target = NSAppleEventDescriptor(bundleIdentifier: MESSAGES_BUNDLE)
    return AEDeterminePermissionToAutomateTarget(target.aeDesc, CORE_CLASS, GET_DATA, ask)
}

/// Starts Messages in the background if needed (Launch Services, no AppleEvent, no prompt), like
/// mailPermissionLaunching. Only `setup messages` passes ask = true.
func messagesPermissionLaunching(ask: Bool) -> OSStatus {
    var s = messagesPermission(ask: false)
    if s == -600 {
        let open = Process()
        open.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        open.arguments = ["-g", "-j", "-b", MESSAGES_BUNDLE]
        try? open.run()
        open.waitUntilExit()
        let deadline = Date().addingTimeInterval(10)
        while s == -600 && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.25)
            s = messagesPermission(ask: false)
        }
    }
    if ask && s != 0 && s != -600 { s = messagesPermission(ask: true) }
    return s
}

func requireMessages() throws {
    gate("appleevents")
    let s = messagesPermissionLaunching(ask: false)
    guard s == 0 else {
        throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": "messages", "status": mailStatusString(s)])
    }
}

let MESSAGES_SCRIPT = """
-- Task 13852: accounts are addressed by index and every property is read in one event
-- ("service type of account 2"), never through `every account` or `set x to <object>` first.
-- On the mini (Darwin 27.2) status and send both failed with "AppleEvent handler failed"
-- (-10000) at `every account`: those calls make Messages return references to its own objects.
-- Each property is read on its own, so one unreadable property no longer hides the account.
on account_list()
    set out to {}
    tell application id "com.apple.MobileSMS"
        set n to count of accounts
        repeat with k from 1 to n
            set acctSvc to ""
            set acctOn to false
            set acctConn to ""
            set acctDesc to ""
            set acctId to ""
            set acctErrs to ""
            try
                set acctSvc to (service type of account k) as text
            on error e number num
                set acctErrs to acctErrs & "service type " & num & "; "
            end try
            try
                set acctOn to ((enabled of account k) is true)
            on error e number num
                set acctErrs to acctErrs & "enabled " & num & "; "
            end try
            try
                set acctConn to (connection status of account k) as text
            on error e number num
                set acctErrs to acctErrs & "connection status " & num & "; "
            end try
            try
                set acctDesc to (description of account k) as text
            on error e number num
                set acctErrs to acctErrs & "description " & num & "; "
            end try
            try
                set acctId to (id of account k) as text
            on error e number num
                set acctErrs to acctErrs & "id " & num & "; "
            end try
            set end of out to {acctSvc, acctOn, acctConn, acctDesc, acctId, acctErrs}
        end repeat
    end tell
    return out
end account_list

-- To a group: the existing chat, only if it is on the approved service. To one person: the
-- participant of the first enabled account of that service (chat ids of 1:1 chats fail, -1728).
-- The chat and the participant are named inside the send itself (no object comes back first).
-- Task 0143: every read before the send is caught and answered "not_sent <error number>", so the
-- caller knows for certain that nothing went out; only the `send` line itself may raise (outcome
-- unknown). The service is checked again on the chosen account right before its send.
on send_text(theService, theHandle, theChat, theBody)
    tell application id "com.apple.MobileSMS"
        if theChat is not "" then
            set chatSvc to ""
            try
                set chatSvc to (service type of account of chat id theChat) as text
            on error e number num
                return "not_sent " & num
            end try
            if chatSvc is not theService then return "service_mismatch"
            send theBody to chat id theChat
            return "sent"
        end if
        set n to 0
        try
            set n to count of accounts
        on error e number num
            return "not_sent " & num
        end try
        set foundIdx to 0
        set lastErr to ""
        repeat with k from 1 to n
            set isMatch to false
            try
                set isMatch to (((service type of account k) as text) is theService and (enabled of account k) is true)
            on error e number num
                set lastErr to num as text
            end try
            if isMatch then
                set foundIdx to k
                exit repeat
            end if
        end repeat
        if foundIdx is 0 then
            if lastErr is not "" then return "not_sent " & lastErr
            return "service_unavailable"
        end if
        set acctSvc to ""
        try
            set acctSvc to (service type of account foundIdx) as text
        on error e number num
            return "not_sent " & num
        end try
        if acctSvc is not theService then return "service_mismatch"
        send theBody to participant theHandle of account foundIdx
        return "sent"
    end tell
end send_text

on get_name()
    tell application id "com.apple.MobileSMS" to return name
end get_name
"""

func runMessages(_ r: Request) throws -> Never {
    let p = r.params
    switch r.name {
    case "messages status":
        try requireMessages()
        let res = try callHandler(MESSAGES_SCRIPT, "account_list", [], service: "messages")
        var accounts: [[String: Any]] = []
        if res.numberOfItems > 0 {
            for i in 1...res.numberOfItems {
                guard let a = res.atIndex(i) else { continue }
                accounts.append([
                    "service_type": a.atIndex(1)?.stringValue ?? "", "enabled": a.atIndex(2)?.booleanValue ?? false,
                    "connection_status": a.atIndex(3)?.stringValue ?? "", "description": a.atIndex(4)?.stringValue ?? "",
                    "id": a.atIndex(5)?.stringValue ?? "",
                ])
                // properties Messages could not read, e.g. "connection status -10000; "
                if let errs = a.atIndex(6)?.stringValue, !errs.isEmpty { accounts[accounts.count - 1]["unreadable"] = errs }
            }
        }
        emitOK(["service": "messages", "status": "authorized", "accounts": accounts, "version": VERSION,
                "disclaimed": ProcessInfo.processInfo.environment["HARBOR_MAC_DISCLAIMED"] == "1"])
    case "messages send":
        let id = p["approval"] as! String
        let t = try textPayload(p)
        try checkApproval(id, hash: t.hash, action: MESSAGES_SEND)  // again, in the process that sends
        try requireMessages()
        try consumeApproval(id, hash: t.hash)
        var detail: [String: Any] = ["approval": id, "approval_consumed": true, "payload_hash": t.hash]
        let res: String
        do {
            res = try callHandler(MESSAGES_SCRIPT, "send_text", [
                NSAppleEventDescriptor(string: t.service), NSAppleEventDescriptor(string: t.to),
                NSAppleEventDescriptor(string: t.chat), NSAppleEventDescriptor(string: t.body),
            ], service: "messages").stringValue ?? ""
        } catch var f as Fail {
            f.detail.merge(detail) { a, _ in a }
            throw f
        }
        detail["outcome"] = res
        switch res {
        case "sent": detail["sent"] = true; emitOK(detail)
        case "service_unavailable", "service_mismatch":
            detail["service"] = t.service
            detail["sent"] = false
            throw Fail(code: .failed, error: res, detail: detail)
        case let x where x.hasPrefix("not_sent"):
            // task 0143: a read before the send failed; the send line never ran, nothing went out
            detail["sent"] = false
            detail["apple_event_error"] = String(x.dropFirst("not_sent".count)).trimmingCharacters(in: .whitespaces)
            throw Fail(code: .failed, error: "not_sent", detail: detail)
        default: throw Fail(code: .failed, error: "send_failed", detail: detail)
        }
    default:
        throw usage("unknown command `\(r.name)`")
    }
}

/// `setup messages`: the only path that may show "harbor-mac wants to control Messages".
func runSetupMessages() throws -> Never {
    gate("appleevents")
    let s = messagesPermissionLaunching(ask: true)
    guard s == 0 else {
        throw Fail(code: .notAuthorized, error: "not_authorized", detail: ["service": "messages", "status": mailStatusString(s)])
    }
    let name = try callHandler(MESSAGES_SCRIPT, "get_name", [], service: "messages").stringValue ?? ""  // one harmless AppleEvent
    emitOK(["service": "messages", "granted": true, "status": "authorized", "app": name])
}
