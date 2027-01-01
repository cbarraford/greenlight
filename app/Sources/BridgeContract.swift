import AppKit
import Foundation
import WebKit

// MARK: - Weak WKScriptMessageHandler Proxy

/// Breaks the `WKUserContentController` -> handler strong reference cycle cleanly.
final class WeakScriptMessageProxy: NSObject, WKScriptMessageHandler {
    private weak var target: (any WKScriptMessageHandler)?

    init(_ target: any WKScriptMessageHandler) {
        self.target = target
        super.init()
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(userContentController, didReceive: message)
    }
}

// MARK: - Central Payload Decoder

/// Typed decoder for untrusted `[String: Any]` JS -> Swift message payloads, with centralized validation and size caps.
struct PayloadDecoder {
    let raw: [String: Any]

    init(_ raw: [String: Any]) {
        self.raw = raw
    }

    var cmd: String? { raw["cmd"] as? String }

    func string(_ key: String, maxLength: Int? = nil) -> String? {
        guard let value = raw[key] as? String else { return nil }
        if let maxLength { return String(value.prefix(maxLength)) }
        return value
    }

    func optionalPath(_ key: String = "path") -> String? {
        string(key).flatMap { $0.isEmpty ? nil : $0 }
    }

    func strictString(_ key: String, maxLength: Int) -> String? {
        guard let value = raw[key] as? String, value.count <= maxLength else { return nil }
        return value
    }

    func nonEmptyTrimmed(_ key: String, maxLength: Int? = nil) -> String? {
        guard let value = raw[key] as? String else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if let maxLength { return String(trimmed.prefix(maxLength)) }
        return trimmed
    }

    func bool(_ key: String, default fallback: Bool = false) -> Bool {
        (raw[key] as? Bool) ?? fallback
    }

    func optionalBool(_ key: String) -> Bool? {
        raw[key] as? Bool
    }

    func int(_ key: String) -> Int? {
        raw[key] as? Int
    }

    func int(_ key: String, default fallback: Int) -> Int {
        (raw[key] as? Int) ?? fallback
    }

    func exactInt(_ key: String) -> Int? {
        if let value = raw[key] as? Int { return value }
        guard let number = raw[key] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
        return Int(exactly: number)
    }

    func numberInt(_ key: String, default fallback: Int = 0) -> Int {
        (raw[key] as? NSNumber)?.intValue ?? fallback
    }

    func numberDouble(_ key: String, default fallback: Double = 0.0) -> Double {
        (raw[key] as? NSNumber)?.doubleValue ?? fallback
    }

    func number(_ key: String) -> NSNumber? {
        raw[key] as? NSNumber
    }

    func uuid(_ key: String) -> UUID? {
        (raw[key] as? String).flatMap(UUID.init(uuidString:))
    }

    func stringArray(_ key: String) -> [String]? {
        raw[key] as? [String]
    }

    /// Decodes an optional nullable `[String]?` key (absent or `NSNull` -> `(true, nil)`; invalid type or over `maxCount` -> `(false, nil)`).
    func nullableStringArray(_ key: String, maxCount: Int? = nil) -> (valid: Bool, value: [String]?) {
        guard let value = raw[key], !(value is NSNull) else { return (true, nil) }
        guard let arr = value as? [String] else { return (false, nil) }
        if let maxCount, arr.count > maxCount { return (false, nil) }
        return (true, arr)
    }

    func dict(_ key: String) -> [String: Any]? {
        raw[key] as? [String: Any]
    }

    func dictArray(_ key: String) -> [[String: Any]]? {
        raw[key] as? [[String: Any]]
    }

    func any(_ key: String) -> Any? {
        raw[key]
    }

    // Validated accessors (delegating to InputValidation.swift)

    func workspaceName(_ key: String) -> String? {
        guard let value = raw[key] as? String, isValidWorkspaceName(value) else { return nil }
        return value
    }

    func posixPath(_ key: String) -> String? {
        guard let value = raw[key] as? String, isValidPosixPath(value) else { return nil }
        return value
    }

    func repoName(_ key: String) -> String? {
        guard let value = raw[key] as? String, isValidRepoName(value) else { return nil }
        return value
    }

    func sessionName(_ key: String) -> String? {
        guard let value = raw[key] as? String, isValidSessionName(value) else { return nil }
        return value
    }

    func moveKind(_ key: String) -> String? {
        guard let value = raw[key] as? String, isValidMoveKind(value) else { return nil }
        return value
    }
}

// MARK: - Inbound Dashboard Commands (dashboard.html -> Swift)

enum DashboardFullSendOp {
    case settings
    case confidence(rawValue: Any?, seq: Int?)
    case toggle(op: String, name: String, host: String?, path: String?, undo: Bool, seq: Int?)
}

struct MergeTarget: Equatable {
    let project: String?
    let forge: String?
    let iid: Int?
    let ref: String?
    let sha: String?
    let target: String?
    let how: String?

    static func decode(_ raw: [String: Any]) -> MergeTarget? {
        func optString(_ key: String, maxLength: Int) -> (ok: Bool, value: String?) {
            guard let v = raw[key], !(v is NSNull) else { return (true, nil) }
            guard let s = v as? String, !s.isEmpty, s.count <= maxLength,
                  !s.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else { return (false, nil) }
            return (true, s)
        }
        let project = optString("project", maxLength: 1024)  // longer than any forge or git allows: a refused payload answers nothing
        let forge = optString("forge", maxLength: 32)
        let ref = optString("ref", maxLength: 64)
        let sha = optString("sha", maxLength: 128)
        let target = optString("target", maxLength: 1024)
        let how = optString("how", maxLength: 64)
        guard project.ok, forge.ok, ref.ok, sha.ok, target.ok, how.ok else { return nil }
        if let f = forge.value, f.range(of: #"\A[a-z0-9_-]{1,32}\z"#, options: .regularExpression) == nil { return nil }
        let iid: Int?
        if let rawIid = raw["iid"], !(rawIid is NSNull) {
            guard let n = PayloadDecoder(raw).exactInt("iid"), n > 0 else { return nil }
            iid = n
        } else {
            iid = nil
        }
        return MergeTarget(project: project.value, forge: forge.value, iid: iid, ref: ref.value, sha: sha.value, target: target.value, how: how.value)
    }

    func jsonString() -> String {
        var obj: [String: Any] = [:]
        if let project { obj["project"] = project }
        if let forge { obj["forge"] = forge }
        if let iid { obj["iid"] = iid }
        if let ref { obj["ref"] = ref }
        if let sha { obj["sha"] = sha }
        if let target { obj["target"] = target }
        if let how { obj["how"] = how }
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
              let text = String(data: data, encoding: .utf8) else { return "{}" }  // never empty: dash.py reads no input as a caller that doesn't say
        return text
    }
}

enum DashboardCommand {
    case ready
    case error(message: String, name: Any, line: Any, col: Any)
    case saveState(state: [String: Any])
    case detach(view: String)
    case unpick(gone: [String]?)
    case project(only: [String]?)
    case window(only: [String]?)
    case pickNew
    case editProjects
    case openPage(name: String, target: [String: Any])
    case basement(path: String, rawResume: Any?)
    case connectSession(path: String, rawResume: Any?)
    case settings
    case palette(actionsMode: Bool)
    case inbox
    case pingOpen(id: UUID, via: String?)
    case roundDone(slot: String, n: Int, settled: Int, answered: Int, secs: Double)
    case answerPing(id: String, text: String, dismiss: Bool)
    case toggleChat
    case floor(at: String)
    case queue
    case approve(id: String, always: Bool)
    case deny(id: String, always: Bool)
    case context(items: [[String: Any]])
    case offer(items: [RunwayOffer])  // ready for the Runway: Chief's card in the chat
    case sendBack(id: String)  // Undo on what the chat sent
    case rescan
    case usageReset(raw: [String: Any])
    case page(name: String, path: String?, req: Int?, fresh: Bool, quick: Bool, host: String?)
    case transcript(name: String, before: String, host: String?, path: String?)
    case logextras(name: String, text: String, req: Int, host: String?, path: String?)
    case logshare(name: String, text: String, req: Int, host: String?, path: String?)
    case stats(window: String)
    case bug(op: String, id: String, upto: Double, never: Bool, auto: Bool, form: Bool, ids: [String], shown: String)
    case copyText(text: String)
    case saveText(text: String, filename: String)
    case ask(name: String, text: String, write: Bool, seq: Int, suggest: Bool, host: String?)
    case answer(name: String, text: String, chat: Bool, pick: Bool, batch: Bool, host: String?)
    case park(name: String, on: Bool, host: String?, path: String?)
    case goal(path: String, text: String)
    case steward(op: String, name: String, host: String?, path: String?)
    case fullsend(DashboardFullSendOp)
    case suggest(name: String, retry: String, host: String?, path: String?)
    case merge(path: String, host: String?, expected: MergeTarget?)
    case undraft(path: String, host: String?)
    case signoff(path: String, host: String?)
    case tree(op: String, path: String, text: String, force: Bool, req: Int?, host: String?, comparison: String)
    case edit(path: String, host: String?)
    case editPrompt(repo: String, kind: String)
    case askChief(text: String, shown: String?)
    case resetAttempts(path: String)
    case run(name: String, prompt: String, kind: String?, saved: Bool, host: String?, path: String?)

    static let maxTextBytes = 4 << 20
    static let maxTreeTextChars = 20_000
    static let maxGoalChars = 2_000
    static let maxChiefPromptChars = 4_000
    static let maxChiefShownChars = 300
    static let maxProjectFilterCount = 100

    static let activeCommands: Set<String> = [
        "run", "merge", "undraft", "signoff", "ask", "answer", "answerPing",
        "approve", "deny", "park", "basement", "connectSession", "editPrompt",
        "steward", "fullsend", "chiefTask", "askChief", "resetAttempts",
        "tree", "goal", "usageReset",
    ]

    static let silentCommands: Set<String> = [
        "ready", "error", "context", "offer", "pingOpen", "roundDone", "saveState", "bug", "floor",
    ]

    static func decode(_ body: [String: Any]) -> DashboardCommand? {
        let d = PayloadDecoder(body)
        guard let cmd = d.cmd else { return nil }
        switch cmd {
        case "ready":
            return .ready
        case "error":
            return .error(
                message: String(describing: d.any("m") ?? ""),
                name: d.any("name") ?? NSNull(),
                line: d.any("line") ?? NSNull(),
                col: d.any("col") ?? NSNull()
            )
        case "saveState":
            guard let state = d.dict("state") else { return nil }
            return .saveState(state: state)
        case "detach":
            guard let view = d.string("view") else { return nil }
            return .detach(view: view)
        case "unpick":
            return .unpick(gone: d.stringArray("gone"))
        case "project":
            let only = d.nullableStringArray("only", maxCount: maxProjectFilterCount)
            guard only.valid else { return nil }
            return .project(only: only.value)
        case "window":
            let only = d.nullableStringArray("only", maxCount: maxProjectFilterCount)
            guard only.valid else { return nil }
            return .window(only: only.value)
        case "pickNew":
            return .pickNew
        case "editProjects":
            return .editProjects
        case "openPage":
            guard let name = d.workspaceName("name") else { return nil }
            return .openPage(name: name, target: d.dict("target") ?? [:])
        case "basement":
            guard let path = d.posixPath("path") else { return nil }
            return .basement(path: path, rawResume: d.any("resume"))
        case "connectSession":
            guard let path = d.posixPath("path") else { return nil }
            return .connectSession(path: path, rawResume: d.any("resume"))
        case "settings":
            return .settings
        case "palette":
            return .palette(actionsMode: d.string("mode") == "actions")
        case "inbox":
            return .inbox
        case "pingOpen":
            guard let id = d.uuid("id") else { return nil }
            return .pingOpen(id: id, via: d.string("via"))
        case "roundDone":
            return .roundDone(
                slot: d.string("slot", maxLength: 40) ?? "",
                n: max(0, d.numberInt("n")),
                settled: max(0, d.numberInt("settled")),
                answered: max(0, d.numberInt("answered")),
                secs: max(0.0, d.numberDouble("secs"))
            )
        case "answerPing":
            guard let id = d.string("id"),
                  let text = d.string("text"),
                  !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
            return .answerPing(id: id, text: text, dismiss: d.bool("dismiss"))
        case "toggleChat":
            return .toggleChat
        case "floor":
            guard let at = d.string("at"), ["runway", "greenlight"].contains(at) else { return nil }
            return .floor(at: at)
        case "queue":
            return .queue
        case "approve":
            guard let id = d.string("id"), UUID(uuidString: id) != nil else { return nil }
            return .approve(id: id, always: d.bool("always"))
        case "deny":
            guard let id = d.string("id"), UUID(uuidString: id) != nil else { return nil }
            return .deny(id: id, always: d.bool("always"))
        case "context":
            guard let items = d.dictArray("items") else { return nil }
            return .context(items: items)
        case "offer":
            guard let items = d.dictArray("items") else { return nil }
            return .offer(items: items.compactMap(RunwayOffer.init))
        case "sendBack":
            guard let id = d.string("id"), UUID(uuidString: id) != nil else { return nil }
            return .sendBack(id: id)
        case "rescan":
            return .rescan
        case "usageReset":
            return .usageReset(raw: body)
        case "page":
            guard let name = d.string("name") else { return nil }
            return .page(name: name, path: d.string("path"), req: d.int("req"), fresh: d.bool("fresh"), quick: d.bool("quick"), host: d.string("host"))
        case "transcript":
            guard let name = d.string("name") else { return nil }
            return .transcript(name: name, before: d.string("before") ?? "", host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "logextras":
            guard let name = d.string("name") else { return nil }
            let req = max(0, min(d.int("req", default: 0), 1_000_000_000))
            return .logextras(name: name, text: d.string("text", maxLength: maxTextBytes) ?? "", req: req, host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "logshare":
            guard let name = d.string("name") else { return nil }
            let req = max(0, min(d.int("req", default: 0), 1_000_000_000))
            return .logshare(name: name, text: d.string("text", maxLength: maxTextBytes) ?? "", req: req, host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "stats":
            return .stats(window: d.string("window") == "30d" ? "30d" : "7d")
        case "bug":
            guard let op = d.string("op"),
                  ["status", "file", "skip", "report", "settings", "notices", "ack_fixes", "reopen", "reopen_skip"].contains(op)
            else { return nil }
            let id = d.string("id", maxLength: 40) ?? ""
            guard !["file", "skip", "reopen", "reopen_skip"].contains(op) || !id.isEmpty else { return nil }
            let rawIDs = Array((d.stringArray("ids") ?? []).prefix(300).filter { !$0.isEmpty && $0.count <= 128 })
            let shown = d.string("shown", maxLength: 8192) ?? ""
            return .bug(op: op, id: id, upto: d.numberDouble("upto"), never: d.bool("never"), auto: d.bool("auto"),
                        form: d.bool("form"), ids: rawIDs, shown: shown)
        case "copyText":
            guard let text = d.string("text", maxLength: maxTextBytes) else { return nil }
            return .copyText(text: text)
        case "saveText":
            guard let text = d.string("text", maxLength: maxTextBytes) else { return nil }
            return .saveText(text: text, filename: d.string("filename") ?? "")
        case "ask":
            guard let name = d.string("name") else { return nil }
            return .ask(
                name: name,
                text: d.string("text") ?? "",
                write: d.bool("write"),
                seq: d.int("seq", default: 0),
                suggest: d.bool("suggest"),
                host: d.string("host")
            )
        case "answer":
            guard let name = d.string("name"), let text = d.string("text"), !text.isEmpty else { return nil }
            return .answer(name: name, text: text, chat: d.bool("chat"), pick: d.bool("pick"), batch: d.bool("batch"), host: d.string("host"))
        case "park":
            guard let name = d.string("name"), let on = d.optionalBool("on") else { return nil }
            return .park(name: name, on: on, host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "goal":
            guard let path = d.posixPath("path"), let text = d.strictString("text", maxLength: maxGoalChars) else { return nil }
            return .goal(path: path, text: text)
        case "steward":
            guard let op = d.string("op"), ["on", "off", "confirm"].contains(op), let name = d.string("name") else { return nil }
            return .steward(op: op, name: name, host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "fullsend":
            guard let op = d.string("op") else { return nil }
            if op == "settings" { return .fullsend(.settings) }
            let seq = (d.raw["seq"] as? NSNumber).flatMap { CFGetTypeID($0) != CFBooleanGetTypeID() ? $0.intValue : nil }
            if op == "confidence" {
                return .fullsend(.confidence(rawValue: d.raw["value"], seq: seq))
            }
            guard ["on", "off"].contains(op), let name = d.string("name") else { return nil }
            return .fullsend(.toggle(op: op, name: name, host: d.string("host", maxLength: 120), path: d.optionalPath(), undo: d.bool("undo"), seq: seq))
        case "suggest":
            guard let name = d.string("name") else { return nil }
            return .suggest(name: name, retry: d.string("retry") ?? "", host: d.string("host", maxLength: 120), path: d.optionalPath())
        case "merge":
            guard let path = d.posixPath("path") else { return nil }
            let expected: MergeTarget?
            if let rawExp = d.raw["expected"], !(rawExp is NSNull) {
                guard let expDict = rawExp as? [String: Any], let parsed = MergeTarget.decode(expDict) else { return nil }
                expected = parsed
            } else {
                expected = nil
            }
            return .merge(path: path, host: d.string("host", maxLength: 120), expected: expected)
        case "undraft":
            guard let path = d.posixPath("path") else { return nil }
            return .undraft(path: path, host: d.string("host", maxLength: 120))
        case "signoff":
            guard let path = d.posixPath("path") else { return nil }
            return .signoff(path: path, host: d.string("host", maxLength: 120))
        case "tree":
            guard let op = d.string("op"), pageTreeOps.contains(op),
                  let path = d.posixPath("path") else { return nil }
            let text = d.string("text") ?? ""
            guard text.count <= maxTreeTextChars else { return nil }
            return .tree(
                op: op,
                path: path,
                text: text,
                force: d.bool("force"),
                req: d.int("req"),
                host: d.string("host"),
                comparison: d.string("comparison") ?? ""
            )
        case "edit":
            guard let path = d.posixPath("path") else { return nil }
            return .edit(path: path, host: d.string("host"))
        case "editPrompt":
            guard let repo = d.repoName("repo") else { return nil }
            return .editPrompt(repo: repo, kind: d.string("kind") ?? "")
        case "askChief":
            guard let trimmed = d.nonEmptyTrimmed("text", maxLength: maxChiefPromptChars) else { return nil }
            let shown = d.string("shown").flatMap { $0.isEmpty ? nil : String($0.prefix(maxChiefShownChars)) }
            return .askChief(text: trimmed, shown: shown)
        case "resetAttempts":
            guard let path = d.posixPath("path") else { return nil }
            return .resetAttempts(path: path)
        case "run":
            guard let name = d.string("name"), let prompt = d.string("prompt"), !prompt.isEmpty else { return nil }
            let path = d.string("path").flatMap { $0.isEmpty ? nil : $0 }
            let kind = d.string("kind")
            let saved = d.bool("saved") && ["ci", "conflicts", "threads"].contains(kind ?? "")
            return .run(name: name, prompt: prompt, kind: d.moveKind("kind"), saved: saved, host: d.string("host", maxLength: 120), path: path)
        default:
            return nil
        }
    }
}

// MARK: - Inbound Terminal Commands (terminal.html -> Swift)

enum TerminalCommand {
    case ready
    case painted
    case open(tid: Int, session: String, ws: String, cols: Int, rows: Int, run: String, from: String, checkFresh: Bool, nextSession: String? = nil)
    case focusWs(ws: String, session: String?, nextSession: String? = nil)
    case `in`(tid: Int, text: String, reply: Bool)
    case size(tid: Int, cols: Int, rows: Int)
    case close(tid: Int, session: String?, ws: String, raw: [String: Any])
    case hide
    case title(text: String, colors: [String], list: [[String: Any]]?)
    case side(open: Bool)
    case only(only: [String]?)
    case window(only: [String]?)
    case look(text: String)
    case band(color: String)
    case trees
    case probeMetrics(host: String)
    case rescan
    case bug
    case usageReset(raw: [String: Any])
    case turn(tid: Int, session: String, ws: String)
    case history(tid: Int, session: String, ws: String)
    case suggest(name: String)
    case tree(op: String, path: String, text: String, force: Bool)
    case palette(actionsMode: Bool)
    case dwim(text: String)
    case dwimUndo(id: UUID?)
    case url(url: String, ws: String?)
    case openFile(ws: String, rawPath: String, cwd: String?, line: Int?, col: Int?)
    case settings(repo: String?, kind: String, tab: String?)
    case up
    case localName(name: String)
    case notify(title: String, body: String, ws: String, pane: Int?, session: String, kind: String)
    case copy(text: String)
    case save(state: Any)
    case name(tab: Int, auto: Bool, text: String)
    case file(tid: Int, ws: String, name: String, data: String)
    case port(port: Int, ws: String)
    case untunnel(port: Int, ws: String)
    case edit(ws: String)
    case canvasReset(reason: String, scale: NSNumber)
    case error(text: String, name: Any, line: Any, col: Any)

    static let maxLookChars = 8_000
    static let maxTreeTextChars = 20_000
    static let maxFileBase64Chars = 14_000_000
    static let maxProjectFilterCount = 100

    static let silentCommands: Set<String> = [
        "in", "size", "band", "title", "notify", "ready", "painted",
        "error", "canvasReset", "localName", "trees", "turn", "focusWs",
    ]

    static func decode(_ body: [String: Any]) -> TerminalCommand? {
        let d = PayloadDecoder(body)
        guard let cmd = d.cmd else { return nil }
        let tid = d.int("id", default: 0)
        let cols = d.int("cols", default: 80)
        let rows = d.int("rows", default: 24)
        let session = d.sessionName("session")

        switch cmd {
        case "ready":
            return .ready
        case "painted":
            return .painted
        case "open":
            guard let session else { return nil }
            return .open(
                tid: tid,
                session: session,
                ws: d.string("ws") ?? "",
                cols: cols,
                rows: rows,
                run: d.string("run") ?? "",
                from: d.string("from") ?? "",
                checkFresh: d.bool("checkFresh"),
                nextSession: d.sessionName("nextSession")
            )
        case "focusWs":
            return .focusWs(ws: d.string("ws") ?? "", session: session, nextSession: d.sessionName("nextSession"))
        case "in":
            return .in(tid: tid, text: d.string("d") ?? "", reply: d.bool("reply"))
        case "size":
            return .size(tid: tid, cols: cols, rows: rows)
        case "close":
            return .close(tid: tid, session: session, ws: d.string("ws") ?? "", raw: body)
        case "hide":
            return .hide
        case "title":
            return .title(
                text: d.string("text", maxLength: 80) ?? "",
                colors: d.stringArray("colors") ?? [],
                list: d.dictArray("list")
            )
        case "side":
            return .side(open: d.bool("open"))
        case "only":
            let only = d.nullableStringArray("only", maxCount: maxProjectFilterCount)
            guard only.valid else { return nil }
            return .only(only: only.value)
        case "window":
            let only = d.nullableStringArray("only")
            guard only.valid else { return nil }
            return .window(only: only.value)
        case "look":
            guard let text = d.strictString("text", maxLength: maxLookChars) else { return nil }
            return .look(text: text)
        case "band":
            return .band(color: d.string("color") ?? "")
        case "trees":
            return .trees
        case "probeMetrics":
            guard let raw = d.strictString("host", maxLength: 64), let target = paneWhere("@" + raw) else { return nil }
            return .probeMetrics(host: target.host)
        case "rescan":
            return .rescan
        case "bug":
            return .bug
        case "usageReset":
            return .usageReset(raw: body)
        case "turn":
            guard let session, let ws = d.string("ws") else { return nil }
            return .turn(tid: tid, session: session, ws: ws)
        case "history":
            guard let session else { return nil }
            return .history(tid: tid, session: session, ws: d.string("ws") ?? "")
        case "suggest":
            guard let name = d.workspaceName("name") else { return nil }
            return .suggest(name: name)
        case "tree":
            guard let op = d.string("op"), sidebarOps.contains(op),
                  let path = d.posixPath("path") else { return nil }
            let text = d.string("text") ?? ""
            guard text.count <= maxTreeTextChars else { return nil }
            return .tree(op: op, path: path, text: text, force: d.bool("force"))
        case "palette":
            return .palette(actionsMode: d.string("mode") == "actions")
        case "dwim":
            guard let text = d.string("text") else { return nil }
            return .dwim(text: text)
        case "dwimUndo":
            return .dwimUndo(id: d.uuid("id"))
        case "url":
            return .url(url: d.string("url") ?? "", ws: d.string("ws"))
        case "openFile":
            return .openFile(
                ws: d.string("ws") ?? "",
                rawPath: (d.string("path") ?? "").trimmingCharacters(in: .whitespacesAndNewlines),
                cwd: d.string("cwd"),
                line: d.exactInt("line"),
                col: d.exactInt("col")
            )
        case "settings":
            return .settings(repo: d.repoName("repo"), kind: d.string("kind") ?? "", tab: d.string("tab"))
        case "up":
            return .up
        case "localName":
            let name = String((d.string("name") ?? "").trimmingCharacters(in: .whitespaces).prefix(60))
            return .localName(name: name)
        case "notify":
            guard let title = d.string("title", maxLength: 200),
                  let body = d.string("body", maxLength: 500) else { return nil }
            return .notify(
                title: title,
                body: body,
                ws: d.string("ws", maxLength: 300) ?? "",
                pane: d.int("pane"),
                session: d.string("session", maxLength: 100) ?? "",
                kind: d.string("kind") ?? ""
            )
        case "copy":
            guard let text = d.string("text") else { return nil }
            return .copy(text: text)
        case "save":
            guard let state = d.any("state"), JSONSerialization.isValidJSONObject(state) else { return nil }
            return .save(state: state)
        case "name":
            return .name(tab: d.int("tab", default: 0), auto: d.bool("auto"), text: d.string("text") ?? "")
        case "file":
            guard let data = d.strictString("data", maxLength: maxFileBase64Chars) else { return nil }
            return .file(tid: tid, ws: d.string("ws") ?? "", name: d.string("name") ?? "", data: data)
        case "port":
            guard let port = d.int("port"), (1024...65535).contains(port) else { return nil }
            return .port(port: port, ws: d.string("ws") ?? "")
        case "untunnel":
            guard let port = d.int("port") else { return nil }
            return .untunnel(port: port, ws: d.string("ws") ?? "")
        case "edit":
            return .edit(ws: d.string("ws") ?? "")
        case "canvasReset":
            guard let reason = d.string("reason"), ["scale", "restored"].contains(reason),
                  let scale = d.number("scale") else { return nil }
            return .canvasReset(reason: reason, scale: scale)
        case "error":
            return .error(
                text: d.string("text") ?? "",
                name: d.any("name") ?? NSNull(),
                line: d.any("line") ?? NSNull(),
                col: d.any("col") ?? NSNull()
            )
        default:
            return nil
        }
    }
}

// MARK: - Typed Outbound JS Facades

/// Compile-time checked outbound facade for `dashboard.html` (`window.mc.*`).
struct DashboardJS {
    let web: WKWebView

    init(_ web: WKWebView) { self.web = web }

    func mode(_ rawJSON: String) { web.callJSRawJSON("window.mc && mc.mode", rawJSON) }
    func restoreState(_ state: Any) { web.callJS("window.mc && mc.restoreState", [state]) }
    func update(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.update", payload) }
    func update(_ obj: [String: Any]) { web.callJS("window.mc && mc.update", [obj]) }
    func heartbeat(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.heartbeat", payload) }
    func openPage(_ name: String) { web.callJS("window.mc && mc.openPage", [name]) }
    func openPage(_ name: String, target: [String: Any]) { web.callJS("window.mc && mc.openPage", [name, target]) }
    func dock(_ name: String) { web.callJS("window.mc && mc.dock", [name]) }
    func undock(_ key: String) { web.callJS("window.mc && mc.undock", [key]) }
    func sendMatch(_ text: String) { web.callJS("window.mc && mc.sendMatch", [text]) }
    func sendSay(_ text: String, id: String, by: Date, done: @escaping (String?) -> Void) {  // what Chief says about it; nil: not one the page can read, or it got there after `by`
        web.callJS("window.mc && mc.sendSay", [text, id, by.timeIntervalSince1970 * 1000]) { r, _ in done((r as? [String: Any])?["reply"] as? String) }
    }
    func offerPick(_ keys: [String]) { web.callJS("window.mc && mc.offerPick", [keys]) }
    func offerNo(_ shown: [String]) { web.callJS("window.mc && mc.offerNo", [shown]) }  // shown: every workspace on the card
    func offerSend(_ keys: [String], id: String, shown: [String], done: @escaping (String?) -> Void) {
        web.callJS("window.mc && mc.offerSend", [keys, id, shown]) { r, _ in done((r as? [String: Any])?["reply"] as? String) }
    }
    func answerState(_ payload: [String: Any]) { web.callJS("window.mc && mc.answerState", [payload]) }
    func pick(_ names: [String], open: Bool) { web.callJS("window.mc && mc.pick", [names, open]) }
    func paths(paths: [String]?, repos: [String]?, dirs: [String]?) {
        web.callJS("window.mc && mc.paths", [paths ?? NSNull(), repos ?? NSNull(), dirs ?? NSNull()])
    }
    func pickProjects(_ list: [[String: Any]], only: [String]?, here: Bool) {
        web.callJS("window.mc && mc.pickProjects", [list, only ?? NSNull(), here])
    }
    func decisions(_ payload: Any) { web.callJS("window.mc && mc.decisions", [payload]) }
    func bell(count: Int, inboxOpen: Bool, asked: Any) { web.callJS("window.mc && mc.bell", [count, inboxOpen, asked]) }
    func chat(open: Bool, missed: Int) { web.callJS("window.mc && mc.chat", [open, missed]) }
    func glance(_ kind: String) { web.callJS("window.mc && mc.glance", [kind]) }
    func rescanned(_ code: Int32) { web.callJS("window.mc && mc.rescanned", [code]) }
    func usageResetResult(_ payload: [String: Any]) { web.callJS("window.mc && mc.usageResetResult", [payload]) }
    func floor(_ f: String) { web.callJS("window.mc && mc.floor", [f]) }  // Runway, or back to the Center view it was on
    func paletteAction(_ kind: String, _ value: String) { web.callJS("window.mc && mc.paletteAction", [kind, value]) }
    func focus(done: ((Any?, Error?) -> Void)? = nil) { web.callJS("window.mc && mc.focus", done: done) }
    func ringPath(_ path: String, done: ((Any?, Error?) -> Void)? = nil) { web.callJS("window.mc && mc.ringPath", [path], done: done) }
    func page(_ payload: [String: Any]) { web.callJS("window.mc && mc.page", [payload]) }
    func transcript(_ payload: [String: Any]) { web.callJS("window.mc && mc.transcript", [payload]) }
    func transcript(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.transcript", payload) }
    func logextras(_ payload: [String: Any]) { web.callJS("window.mc && mc.logextras", [payload]) }
    func logextras(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.logextras", payload) }
    func logshared(_ payload: [String: Any]) { web.callJS("window.mc && mc.logshared", [payload]) }
    func logshared(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.logshared", payload) }
    func bug(_ payload: [String: Any]) { web.callJS("window.mc && mc.bug", [payload]) }
    func stats(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.stats", payload) }
    func saved(ok: Bool, error: String? = nil) {
        var payload: [String: Any] = ["ok": ok]
        if let error { payload["error"] = error }
        web.callJS("window.mc && mc.saved", [payload])
    }
    func asked(_ payload: [String: Any]) { web.callJS("window.mc && mc.asked", [payload]) }
    func answered(_ payload: [String: Any]) { web.callJS("window.mc && mc.answered", [payload]) }
    func answered(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.answered", payload) }
    func fsWrote(_ payload: [String: Any]) { web.callJS("window.mc && mc.fsWrote", [payload]) }
    func parked(_ payload: [String: Any]) { web.callJS("window.mc && mc.parked", [payload]) }
    func goaled(_ payload: [String: Any]) { web.callJS("window.mc && mc.goaled", [payload]) }
    func steward(_ payload: [String: Any]) { web.callJS("window.mc && mc.steward", [payload]) }
    func fullsend(_ payload: [String: Any]) { web.callJS("window.mc && mc.fullsend", [payload]) }
    func fullsendConf(_ payload: [String: Any]) { web.callJS("window.mc && mc.fullsendConf", [payload]) }
    func round(_ payload: [String: Any]) { web.callJS("window.mc && mc.round", [payload]) }
    func queue(_ open: Bool) { web.callJS("window.mc && mc.queue", [open]) }
    func suggest(_ payload: [String: Any], ticket: String = "", displaced: [String] = []) {
        web.callJS("window.mc && mc.suggest", [payload, ticket, displaced])
    }
    func merged(_ payload: [String: Any]) { web.callJS("window.mc && mc.merged", [payload]) }
    func merged(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.merged", payload) }
    func tree(_ payload: [String: Any]) { web.callJS("window.mc && mc.tree", [payload]) }
    func ran(_ payload: [String: Any]) { web.callJS("window.mc && mc.ran", [payload]) }
    func ran(_ payload: ValidatedJSON) { web.callJSRawJSON("window.mc && mc.ran", payload) }
    func keysLeft(done: ((Any?, Error?) -> Void)? = nil) { web.callJS("window.keysLeft", done: done) }
    func keysBack(done: ((Any?, Error?) -> Void)? = nil) { web.callJS("window.keysBack", done: done) }
    func editor(_ name: String) { web.callJS("window.mc && mc.editor", [name]) }
}

/// Compile-time checked outbound facade for `terminal.html` (`window.term.*`).
struct TerminalJS {
    let web: WKWebView

    init(_ web: WKWebView) { self.web = web }

    func bootstrap(_ boot: [String: Any]) { web.callJS("window.term && term.bootstrap", [boot]) }
    func looked(_ text: String) { web.callJS("term.looked", [text]) }
    func turn(_ payload: [String: Any]) { web.callJS("window.term && term.turn", [payload]) }
    func history(tid: Int, text: String) { web.callJS("window.term && term.history", [tid, text]) }
    func tree(_ payload: ValidatedJSON) { web.callJSRawJSON("window.term && term.tree", payload) }
    func named(tab: Int, name: String) { web.callJS("window.term && term.named", [tab, name]) }
    func filed(tid: Int, path: String) { web.callJS("window.term && term.filed", [tid, path]) }
    func rescanned(_ code: Int32) { web.callJS("window.term && term.rescanned", [code]) }
    func usageResetResult(_ payload: [String: Any]) { web.callJS("window.term && term.usageResetResult", [payload]) }
    func workspaces(_ payload: ValidatedJSON) { web.callJSRawJSON("window.term && term.workspaces", payload) }
    func paletteSnapshot(done: @escaping (Any?, Error?) -> Void) { web.callJS("window.term && term.paletteSnapshot", [], done: done) }
    func runPaletteActionIfRestored(_ args: [Any], done: @escaping (Any?, Error?) -> Void) {
        web.callJS("(...a) => window.term?.isRestored?.() ? (term.runPaletteAction(...a), 1) : 0", args, done: done)
    }
    func chiefTabs(done: @escaping (Any?, Error?) -> Void) { web.callJS("window.term && term.chiefTabs", [], done: done) }
    func chiefAct(_ args: [String], done: @escaping (Any?, Error?) -> Void) { web.callJS("window.term && term.chiefAct", args, done: done) }
    func isRestored(done: @escaping (Any?, Error?) -> Void) {
        web.callJS("() => window.term?.isRestored?.() ? 1 : 0", done: done)
    }
    func runPaletteAction(_ args: [Any]) { web.callJS("window.term && term.runPaletteAction", args) }
    func dwimToast(message: String, action: Any, id: String) { web.callJS("window.term && term.dwimToast", [message, action, id]) }
    func only(_ only: [String]?) { web.callJS("window.term && term.only", [only ?? NSNull()]) }
    func projects(_ list: [[String: Any]]) { web.callJS("term.projects", [list]) }
    func opens(_ floor: String) { web.callJS("window.term && term.opens", [floor]) }
    func pickProjects(_ open: Bool) { web.callJS("window.pickProjects", [open]) }
    func closeAll(done: @escaping (Any?, Error?) -> Void) { web.callJS("window.term && term.closeAll", [], done: done) }
    func accent(_ id: String) { web.callJS("window.term && term.accent", [id]) }
    /// Settings › Appearance › Theme and its Advanced colours (variable → CSS value) for the current appearance.
    func theme(_ id: String, _ vars: [String: String]) { web.callJS("window.term && term.theme", [id, vars]) }
    func font(_ font: Any) { web.callJS("window.term && term.font", [font]) }
    func openWorkspace(path: String, resume: [String: String], collapsed: Bool, done: @escaping (Any?, Error?) -> Void) {
        web.callJS("window.term && ((p, r, c) => (term.opens('basement', c), term.ws(p, r), 1))", [path, resume, collapsed], done: done)
    }
    func openFloor(_ floor: String, collapsed: Bool, done: @escaping (Any?, Error?) -> Void) {
        web.callJS("window.term && ((v, c) => (term.opens(v, c), 1))", [floor, collapsed], done: done)
    }
    func openAndCheckRestored(floor: Any, collapsed: Bool, path: Any, resume: Any, done: @escaping (Any?, Error?) -> Void) {
        web.callJS(
            "window.term && ((v, c, p, r) => (v && term.opens(v, c), p && term.ws(p, r), term.isRestored?.() ? 2 : 1))",
            [floor, collapsed, path, resume],
            done: done
        )
    }
    func follow(_ path: String) { web.callJS("window.term && term.follow", [path]) }
    func focusInfo(done: @escaping (Any?, Error?) -> Void) { web.callJS("window.term && term.focusInfo", done: done) }
    func showPaneOrFollow(pane: Int, ws: String, session: String) {
        web.callJS("window.term && ((id, ws, session) => term.showPane(id, ws, session) || term.follow(ws))", [pane, ws, session])
    }
    func focus() { web.callJS("window.term && term.focus", []) }
    func exited(tid: Int, code: Int) { web.callJS("window.term && term.exited", [tid, code]) }
    func networkUp() { web.callJS("window.term && term.networkUp", []) }
    func tunnel(key: String, state: String) { web.callJS("window.term && term.tunnel", [key, state]) }
    func toast(_ text: String) { web.callJS("window.term && term.toast", [text]) }
    func setHostMetrics(_ payload: ValidatedJSON) { web.callJSRawJSON("window.term && term.setHostMetrics", payload) }
    func closeTab() { web.callJS("window.term && term.closeTab", []) }
    func mode(mode: Any, lightBg: Any, lightFg: Any) { web.callJS("window.term && term.mode", [mode, lightBg, lightFg]) }
    func asked(_ workspaces: [String]) { web.callJS("window.term && term.asked", [workspaces]) }
    func localName(_ name: String) { web.callJS("window.term && term.localName", [name]) }
    func editor(_ name: String) { web.callJS("window.term && term.editor", [name]) }
    func slide(_ value: Double) { web.callJS("window.term && term.slide", [value]) }
    func newWindowIfFree() { web.callJS("window.newWindowIfFree") }
}

extension WKWebView {
    var dashboardJS: DashboardJS { DashboardJS(self) }
    var terminalJS: TerminalJS { TerminalJS(self) }
}

// MARK: - Per-WebView Sync State

/// Tracks last-pushed dashboard surface state so redundant WebView IPC is skipped and reloads reset cleanly.
struct DashboardSyncState: Equatable {
    var repos = ""
    var mono = ""
    var bell = ""
    var bellSig = ""
    var decisions = ""
    var decisionsSig = ""
    var chat = ""
    var editor = ""

    /// Resets all cached keys (e.g. when an L1 dashboard page reloads).
    mutating func reset() {
        repos = ""
        mono = ""
        bell = ""
        bellSig = ""
        decisions = ""
        decisionsSig = ""
        chat = ""
        editor = ""
    }

    /// Resets per-surface keys pushed on the next tick after main dashboard `ready` (preserving `repos`).
    mutating func resetSurface() {
        mono = ""
        bell = ""
        decisions = ""
        chat = ""
        editor = ""
    }

    /// Forces bell and decisions to re-push on the next tick when scoped state changes.
    mutating func invalidateScoped() {
        bell = ""
        decisions = ""
        decisionsSig = ""
    }

    /// Forces decisions to re-push on the next tick for an L1 window.
    mutating func invalidateDecisions() {
        decisions = ""
        decisionsSig = ""
    }
}

/// Tracks last-pushed terminal chrome state so redundant WebView IPC is skipped and reloads reset cleanly.
struct TerminalSyncState: Equatable {
    var themeName = ""
    var localName = localDefault
    var sidebarSlide = 0.25
    var editor = ""

    mutating func reset() {
        themeName = ""
        localName = localDefault
        sidebarSlide = 0.25
        editor = ""
    }
}
