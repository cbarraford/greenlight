import Foundation

/// A paired host: its phone server's address (scripts/phone_api.py) and this phone's token for it.
struct Host: Codable, Identifiable, Hashable, Sendable {
    let url: URL, name: String, token: String
    let device: String  // this phone's id there: a push says which host sent it with this
    var id: URL { url }
}

/// One open question, as phone_answers.view() sends it.
struct Question: Codable, Identifiable, Hashable, Sendable {
    struct Option: Codable, Hashable, Sendable {
        let label: String, does: String
        let held: String?  // why this answer can't be given from a phone
    }
    let id: String
    let seen: String  // what was on this screen: sent back with the answer, so one meant for an older question is refused
    let question: String
    let asked: Double
    let workspace: String?, goal: String?
    let options: [Option]
    var suggest: Suggestion?
    var typed_held: String?  // why it can't be answered in your own words
    var project: String? = nil
    var projects: [String]? = nil

    /// Every distinct non-empty project name this question belongs to (empty when host-wide or from an older host).
    var allProjects: [String] {
        var seen = Set<String>()
        return ((projects ?? []) + [project].compactMap { $0 })
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    /// What Chief would pick, and how often you picked the same: `agree` of the last `count` like it.
    struct Suggestion: Codable, Hashable, Sendable {
        let choice: String, agree: Int?, count: Int?
        var words: String {
            let past = agree.flatMap { a in count.map { n in n > 0 ? " You chose this \(a) of \(n) times." : "" } } ?? ""
            return "Chief suggests “\(choice)”.\(past)"
        }
    }

    /// Chief's suggestion, when that answer can be given from here.
    var offered: Suggestion? { suggest.flatMap { s in options.contains { $0.label == s.choice && $0.held == nil } ? s : nil } }
    var askedAt: Date { Date(timeIntervalSince1970: asked) }
    var about: String? { [goal, workspace].compactMap { $0 }.first { !$0.isEmpty } }
    var headline: String { about.map { "Holds up \($0)" } ?? "Needs you" }

    static func count(_ n: Int) -> String {
        let words = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
        return (n < words.count ? words[n] : "\(n)") + (n == 1 ? " answer needed" : " answers needed")
    }
}

/// One host's goals, what shipped and what Chief decided there (scripts/phone_loft.py).
struct LoftPage: Codable, Hashable, Sendable {
    struct Shipped: Codable, Identifiable, Hashable, Sendable {
        let id: String, title: String, at: Double
        var project: String? = nil
    }
    struct Decided: Codable, Identifiable, Hashable, Sendable {
        let what: String, why: String, goal: String, workspace: String, at: Double
        var project: String? = nil
        var id: Self { self }
    }
    let goals: [Goal], shipped: [Shipped], decided: [Decided], confidence: String
}

struct Goal: Codable, Identifiable, Hashable, Sendable {
    /// Most urgent first; `done` is only ever a part's. A word this app doesn't know yet counts as quiet.
    enum Kind: String, Codable, CaseIterable, Sendable {
        case needs, off, move, track, quiet, done
        init(from d: any Decoder) throws { self = Kind(rawValue: try d.singleValueContainer().decode(String.self)) ?? .quiet }
        var rank: Int { Kind.allCases.firstIndex(of: self) ?? 0 }
        var urgent: Bool { self == .needs || self == .off || self == .move }
    }
    struct Progress: Codable, Hashable, Sendable { let done: Int, of: Int, unit: String }
    /// One of its workspaces. A PR open in two is one part.
    struct Part: Codable, Identifiable, Hashable, Sendable {
        let id: String, title: String, kind: Kind, say: String
        var workspace: String?  // Space.id; an older host sends none
        var driven: Bool?       // by Chief; the same
        var project: String? = nil

        /// The same but for its project, which Store fills in from another host's copy when this one's host is older.
        func isCopy(_ other: Part) -> Bool {
            var mine = self
            mine.project = other.project
            return mine == other
        }
    }
    // var: what Store joins from every host's copy
    var id: String, title: String
    var kind: Kind
    var say: String
    var progress: Progress
    var driven: Int             // workspaces Chief drives, of those still going: the most on any one host
    var moved: Double
    let asks: [String]          // Question.id
    var parts: [Part]?          // most urgent first; an older host sends none
    var project: String? = nil

    var detail: String { progress.of > 1 ? "\(say). \(progress.done) of \(progress.of) \(progress.unit) done" : say }

    /// Distinct non-empty project names on this goal or its parts (empty from an older host).
    var allProjects: [String] {
        var seen = Set<String>()
        return ([project] + (parts ?? []).map(\.project))
            .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }
}

/// One host's Runway: Chief's tracks over five stages, step moves and recent merges (scripts/phone_runway.py).
struct RunwayPage: Codable, Hashable, Sendable {
    struct Move: Codable, Hashable, Sendable {
        let at: Double
        let from: Double?
        let to: Double?
    }
    /// Most urgent first. A word this app doesn't know yet counts as track.
    enum Kind: String, Codable, CaseIterable, Sendable {
        case needs, off, move, track, parked
        init(from d: any Decoder) throws { self = Kind(rawValue: try d.singleValueContainer().decode(String.self)) ?? .track }
        var rank: Int { Kind.allCases.firstIndex(of: self) ?? 0 }
        var urgent: Bool { self == .needs || self == .off || self == .move }
    }
    struct Track: Codable, Identifiable, Hashable, Sendable {
        let id: String
        let workspace: String
        let pr: Int?
        let ref: String
        let title: String
        let kind: Kind
        let say: String
        let waiting: Bool
        let stage: String
        let pos: Double
        let back: Bool
        let at: Double
        let since: Double
        let asked_at: Double
        let moves: [Move]
        var project: String? = nil

        var clampedPos: Double { pos.isFinite ? min(max(pos, 0), 1) : 0.05 }

        /// Where this change stood at `looked`, and whether it moved forward or was sent back since then (rwyTrack + sentBack in app/dashboard.html).
        func progress(since looked: Double) -> (was: Double, moved: Bool, sentBack: Bool) {
            let now = clampedPos
            guard looked > 0 else { return (now, false, back) }
            var was: Double?
            for mv in moves {
                if mv.at <= looked { was = mv.to } else if was == nil { was = mv.from }
            }
            let rawWas = was.flatMap { $0.isFinite ? min(max($0, 0), 1) : nil }
            let start = rawWas.map { min($0, now) } ?? now
            let moved = now - start > 0.001
            let wentBack = (rawWas.map { $0 > now + 0.001 } ?? false) && kind == .track && !waiting
            return (start, moved, wentBack)
        }
    }
    struct Proof: Codable, Hashable, Sendable {
        enum State: String, Codable, Sendable {
            case full, part, none
            init(from d: any Decoder) throws { self = State(rawValue: try d.singleValueContainer().decode(String.self)) ?? .none }
        }
        let name: String
        let state: State
    }
    struct Merged: Codable, Identifiable, Hashable, Sendable {
        static let maxMarks = 16

        let id: String
        let pr: Int?
        let ref: String
        let title: String
        let at: Double
        let checked: Int
        let part: Int
        let of: Int
        let summary: String
        var proof: [Proof]?
        var project: String? = nil

        /// One mark per quality in order; bounded so malformed payloads never over-allocate.
        var marks: [Proof.State] {
            if let proof, !proof.isEmpty { return proof.prefix(Self.maxMarks).map(\.state) }
            let total = min(max(of, 0), Self.maxMarks)
            let full = max(0, min(checked, total))
            let partial = max(0, min(part, total - full))
            let none = max(0, total - full - partial)
            return Array(repeating: .full, count: full) + Array(repeating: .part, count: partial) + Array(repeating: .none, count: none)
        }
    }
    let stages: [String]
    let tracks: [Track]
    let merged: [Merged]
}

/// One host's workspaces (scripts/phone_center.py).
struct BoardPage: Codable, Hashable, Sendable { let workspaces: [Space] }

/// A workspace as a hex shows it.
struct Space: Codable, Identifiable, Hashable, Sendable {
    /// Most urgent first. A word this app doesn't know yet counts as quiet.
    enum State: String, Codable, CaseIterable, Sendable {
        case needs, crashed, raised, working, ci, queued, quiet, done
        init(from d: any Decoder) throws { self = State(rawValue: try d.singleValueContainer().decode(String.self)) ?? .quiet }
        var rank: Int { State.allCases.firstIndex(of: self) ?? 0 }
    }
    let id: String, name: String, title: String, project: String
    let ref: String, url: String  // its PR, or empty
    let state: State
    let agent: String, next: String
}

/// A workspace's own page.
struct SpacePage: Codable, Hashable, Sendable {
    struct Option: Codable, Hashable, Sendable { let key: String, label: String, does: String, held: String? }
    /// What its agent is stopped on. `seen` goes back with the answer, so one meant for an older question is refused.
    struct Ask: Codable, Hashable, Sendable {
        let seen: String, question: String, typed_held: String?
        let options: [Option]
    }
    struct Agent: Codable, Hashable, Sendable { let state: String, type: String, since: Double? }
    let name: String, title: String, ref: String, url: String, state: Space.State
    let goal_text: String
    let stages: [String], stage: String?, at: String
    let `do`: String, by: String, said: String
    var ask: Ask?
    var asks: [String]?  // Question.id, the ones about it
    let agent: Agent
    let terminal: Bool
    var link: URL? { URL(string: url).flatMap { $0.scheme == "https" ? $0 : nil } }
    /// What the phone may store: what its agent asks is read off the terminal.
    var kept: SpacePage { var p = self; p.ask = nil; return p }
}

/// Something typed or pressed for an agent. The host types an `id` once, so sending it again after a lost reply is safe.
struct Message: Encodable, Sendable {
    var id = UUID().uuidString
    let seen: String?, key: String?, text: String?
    /// Words are the same whatever is asked by now: the first try may have answered it. A choice's key means something else on another question.
    func same(_ o: Message) -> Bool { (key, text) == (o.key, o.text) && (text != nil || seen == o.seen) }
}

/// One Chief chat tab on a host (scripts/chat_tabs.py + phone_chief.py).
struct ChatTab: Codable, Identifiable, Hashable, Sendable {
    let id: String
    let title: String
    let running: Bool
    let asking: Bool
    let reply_at: Double

    static let main = ChatTab(id: "main", title: "Main", running: false, asking: false, reply_at: 0)
}

/// One of your messages to Chief and its reply (scripts/phone_chief.py). kind: "you", "answer" (to a question) or "allowed".
struct ChatLine: Codable, Identifiable, Hashable, Sendable {
    let id: String, kind: String, text: String, at: Double, about: String
    let lost: String?       // "unsure": it may not have reached Chief
    let decided: String?    // "allowed" or "denied": what its reply asked for
    var why: String?        // why nothing came of allowing it: it can be allowed again
    var reply: Turn?
}

/// Chief's reply so far. `rev` grows with it.
struct Turn: Codable, Hashable, Sendable {
    struct Step: Codable, Hashable, Sendable { let title: String, ok: Bool? }
    struct Approval: Codable, Hashable, Sendable { let id: String, tool: String, what: String, held: Bool }
    let turn: String, rev: Int, state: String, text: String, status: String
    let steps: [Step], options: [String], approvals: [Approval]
    let tabs: [ChatTab]?
    let tabs_rev: Int?
    let selected: String?
    let select_seq: Int?
    var over: Bool { state != "running" }

    init(turn: String, rev: Int, state: String, text: String, status: String,
         steps: [Step], options: [String], approvals: [Approval],
         tabs: [ChatTab]? = nil, tabs_rev: Int? = nil, selected: String? = nil, select_seq: Int? = nil) {
        self.turn = turn; self.rev = rev; self.state = state; self.text = text; self.status = status
        self.steps = steps; self.options = options; self.approvals = approvals
        self.tabs = tabs; self.tabs_rev = tabs_rev; self.selected = selected; self.select_seq = select_seq
    }
}

/// The host takes an `id` once, so sending one again after a lost reply is safe.
struct Saying: Encodable, Sendable {
    var id = UUID().uuidString
    let text: String
    var tab: String? = nil

    /// The same words as one with no word back are that one again. Not when that's the very message the host lists as `lost`: you ask for it anew.
    static func next(_ text: String, after unsure: Saying?, lost: String? = nil, tab: String? = nil) -> Saying {
        if let unsure, unsure.text == text, unsure.tab == tab, lost?.hasSuffix(unsure.id) != true { return unsure }
        return Saying(text: text, tab: tab)
    }

    static let most = 4000  // the host counts Unicode scalars (phone_answers.MAX_TEXT)
    /// What sending a lost message again says. An answer names its question, as far as that fits.
    static func again(_ l: ChatLine) -> String {
        let about = l.about.unicodeScalars, room = most - "My answer to “…”: ".unicodeScalars.count - l.text.unicodeScalars.count
        if about.isEmpty || room < 20 { return l.text }
        return "My answer to “\(about.count > room ? String(about.prefix(room)) + "…" : l.about)”: \(l.text)"
    }
}
struct Decision: Encodable, Sendable {
    var id = UUID().uuidString
    let asked: String, ids: [String], allow: Bool
    var tab: String? = nil
    /// This one, or the one with no word back when it's the same: that keeps its id.
    func after(_ unsure: Decision?) -> Decision { unsure.flatMap { (asked, ids, allow, tab) == ($0.asked, $0.ids, $0.allow, $0.tab) ? $0 : nil } ?? self }
}

/// When Greenlight holds what would interrupt you, as every host keeps it (scripts/away.py). The newest edit, by `at`, wins.
struct Away: Codable, Equatable, Sendable {
    var enabled: Bool, start: Int, end: Int  // minutes after midnight
    var tz: String, interrupt: [String], at: Double
}

/// Why a host's answer isn't there.
enum Trouble: Error, Equatable {
    case unreachable        // no connection: Tailscale is off, or the host is down
    case notRunning         // the tailnet address answers, the phone server behind it doesn't
    case unpaired           // it revoked this phone
    case refused(String)    // it said why
}

/// What the host did with an answer.
enum Outcome: Equatable {
    case recorded
    case passed             // to Chief, who carries it out
    case closed             // answered or closed already
    case changed            // not the question this phone showed: nothing was recorded
    case held(String)
}

/// Where a phone server may be: https anywhere, plain http only on this device in Debug builds (tests).
enum HostAddress {
    #if DEBUG
    static let defaultAllowLoopbackHTTP = true
    #else
    static let defaultAllowLoopbackHTTP = false
    #endif

    static func parse(_ text: String, allowLoopbackHTTP: Bool = defaultAllowLoopbackHTTP) -> URL? {
        let raw = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var c = URLComponents(string: raw.contains("://") ? raw : "https://" + raw),
              let scheme = c.scheme?.lowercased(), let host = c.host?.lowercased(), !host.isEmpty,
              c.user == nil, c.password == nil else { return nil }
        let allowed = scheme == "https" || (allowLoopbackHTTP && scheme == "http" && ["127.0.0.1", "localhost"].contains(host))
        guard allowed else { return nil }
        c.scheme = scheme
        c.host = host
        c.path = ""
        c.query = nil
        c.fragment = nil
        return c.url
    }
}

/// What `phone_api.py pair` prints: greenlight://pair?url=…&code=…
struct PairLink: Hashable, Sendable {
    let url: URL, code: String

    init?(url: URL, code: String) {
        (self.url, self.code) = (url, code.trimmingCharacters(in: .whitespacesAndNewlines))
        if self.code.isEmpty { return nil }
    }

    init?(_ link: URL) {
        guard link.scheme?.lowercased() == "greenlight", link.host()?.lowercased() == "pair",
              let q = URLComponents(url: link, resolvingAgainstBaseURL: false)?.queryItems,
              let url = q.first(where: { $0.name == "url" })?.value.flatMap({ HostAddress.parse($0) }),
              let code = q.first(where: { $0.name == "code" })?.value else { return nil }
        self.init(url: url, code: code)
    }

    /// The first link in copied text, which may have the words around it too.
    init?(in text: String) {
        guard let word = text.split(whereSeparator: \.isWhitespace).first(where: { $0.lowercased().hasPrefix("greenlight://") }),
              let link = URL(string: String(word)) else { return nil }
        self.init(link)
    }
}

/// A `greenlight://` link that opens a screen in the app. Any web page can open one, so it may only show a screen, never send an answer.
enum AppLink: Hashable, Sendable {
    case loft
    case question(device: String, id: String)

    init?(_ link: URL) {
        guard link.scheme?.lowercased() == "greenlight", let host = link.host()?.lowercased() else { return nil }
        let q = URLComponents(url: link, resolvingAgainstBaseURL: false)?.queryItems ?? []
        switch host {
        case "loft": self = .loft
        case "question":
            let device = q.first(where: { $0.name == "host" })?.value?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let id = q.first(where: { $0.name == "id" })?.value?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            guard !device.isEmpty, !id.isEmpty else { return nil }
            self = .question(device: device, id: id)
        default: return nil
        }
    }

    var url: URL {
        var c = URLComponents()
        c.scheme = "greenlight"
        switch self {
        case .loft:
            c.host = "loft"
        case .question(let device, let id):
            c.host = "question"
            c.queryItems = [.init(name: "host", value: device), .init(name: "id", value: id)]
        }
        return c.url!
    }
}

/// Calls to one phone server.
enum API {
    private static let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral  // each request has its own time limit, which counts over one set here
        c.httpCookieStorage = nil
        c.urlCache = nil
        return URLSession(configuration: c, delegate: NoRedirects(), delegateQueue: nil)
    }()

    /// How long a host gets to answer, in seconds, unless a call says otherwise.
    static let usual: TimeInterval = limit(CommandLine.arguments)
    static func limit(_ args: [String]) -> TimeInterval {
        #if DEBUG
        // a UI test's launch argument, as in App.swift, which the widget doesn't have
        if let i = args.firstIndex(of: "-timeout"), args.count > i + 1, let secs = Double(args[i + 1]) { return secs }
        #endif
        return 10
    }

    /// Never follow a redirect: it would carry the token to another address.
    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_: URLSession, task _: URLSessionTask, willPerformHTTPRedirection _: HTTPURLResponse, newRequest _: URLRequest) async -> URLRequest? { nil }
    }

    private struct Fault: Decodable { let why: String?, did: String? }

    private static func call(_ method: String, _ url: URL, token: String? = nil, etag: String? = nil, body: (any Encodable & Sendable)? = nil, secs: TimeInterval = usual, retryLost: Bool = false) async throws(Trouble) -> (Int, Data, String?) {
        var r = URLRequest(url: url, timeoutInterval: secs)
        r.httpMethod = method
        if let token { r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let etag { r.setValue(etag, forHTTPHeaderField: "If-None-Match") }
        if let body {
            r.httpBody = try? JSONEncoder().encode(body)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        var got = await load(r)
        // a connection kept from before the phone moved networks or a widget extension woke is found dead on its next use; reads and idempotent widget answers are safe to send again
        if case .failure(let e) = got, let code = (e as? URLError)?.code,
           (method == "GET" && code == .networkConnectionLost) || (retryLost && (code == .networkConnectionLost || code == .timedOut)),
           (try? await Task.sleep(for: .milliseconds(500))) != nil { got = await load(r) }
        guard case .success(let (data, reply)) = got, let http = reply as? HTTPURLResponse else { throw .unreachable }
        return (http.statusCode, data, http.value(forHTTPHeaderField: "ETag"))
    }

    private static func load(_ r: URLRequest) async -> Result<(Data, URLResponse), any Error> {
        do { return .success(try await session.data(for: r)) } catch { return .failure(error) }
    }

    private static func fault(_ code: Int, _ data: Data) -> Trouble {
        let f = try? JSONDecoder().decode(Fault.self, from: data)
        if code == 401 { return .unpaired }
        if let why = f?.why { return .refused(why) }
        return code >= 500 ? .notRunning : .refused("That address answered, but it isn't a Greenlight phone server.")
    }

    private static func decode<T: Decodable>(_: T.Type, _ data: Data) throws(Trouble) -> T {
        guard let v = try? JSONDecoder().decode(T.self, from: data) else { throw .refused("This host's Greenlight and this app don't match. Update both.") }
        return v
    }

    /// `held`: this phone's token for that address, if it has one. A host that already allowed this phone doesn't ask about it again.
    static func pair(_ link: PairLink, phone: String, held: String? = nil) async throws(Trouble) -> Host {
        struct Paired: Decodable { let token: String, name: String, device: String }
        let (code, data, _) = try await call("POST", link.url.appending(path: "v1/pair"), token: held, body: ["code": link.code, "name": phone])
        guard code == 200 else { throw fault(code, data) }
        let p = try decode(Paired.self, data)
        return Host(url: link.url, name: p.name, token: p.token, device: p.device)
    }

    /// The host's open questions, each id once so the app, the badge and the widget count the same, or nil when they're the ones `etag` came with.
    static func questions(_ h: Host, etag: String?, secs: TimeInterval = usual) async throws(Trouble) -> (questions: [Question], etag: String?)? {
        struct Page: Decodable { let questions: [Question] }
        var ids = Set<String>()
        return try await page(Page.self, h, "v1/questions", etag, secs).map { ($0.0.questions.filter { ids.insert($0.id).inserted }, $0.1) }
    }

    static func loft(_ h: Host, etag: String?) async throws(Trouble) -> (LoftPage, etag: String?)? { try await page(LoftPage.self, h, "v1/loft", etag) }

    static func runway(_ h: Host, etag: String?) async throws(Trouble) -> (RunwayPage, etag: String?)? { try await page(RunwayPage.self, h, "v1/runway", etag) }

    static func board(_ h: Host, etag: String?) async throws(Trouble) -> (BoardPage, etag: String?)? { try await page(BoardPage.self, h, "v1/center", etag) }
    static func space(_ h: Host, _ id: String, etag: String?) async throws(Trouble) -> (SpacePage, etag: String?)? { try await page(SpacePage.self, h, "v1/center/\(id)", etag) }

    static func terminal(_ h: Host, _ id: String, etag: String?) async throws(Trouble) -> (lines: [String], etag: String?)? {
        struct Page: Decodable { let lines: [String] }
        return try await page(Page.self, h, "v1/center/\(id)/terminal", etag).map { ($0.0.lines, $0.1) }
    }

    /// nil once its agent has it, else why not.
    static func tell(_ h: Host, _ id: String, _ m: Message) async throws(Trouble) -> String? {
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/center/\(id)/tell"), token: h.token, body: m)
        let f = try? JSONDecoder().decode(Fault.self, from: data)
        guard let did = f?.did else { throw fault(code, data) }
        return did == "sent" ? nil : f?.why ?? "Its agent didn't take that."
    }

    /// The voice service this host's Live Chat goes to, or nil without one.
    static func voice(_ h: Host) async throws(Trouble) -> String? {
        struct About: Decodable { let live: String? }
        return try await page(About.self, h, "v1/host", nil)?.0.live
    }

    struct Chat: Decodable, Sendable {
        let tab: String?
        let tabs: [ChatTab]?
        let tabs_rev: Int?
        let selected: String?
        let select_seq: Int?
        let messages: [ChatLine]
    }
    static func chief(_ h: Host, tab: String? = nil, etag: String?) async throws(Trouble) -> (Chat, etag: String?)? {
        var url = h.url.appending(path: "v1/chief")
        if let tab { url = url.appending(queryItems: [.init(name: "tab", value: tab)]) }
        let (code, data, tag) = try await call("GET", url, token: h.token, etag: etag, secs: usual)
        if code == 304 { return nil }
        guard code == 200 else { throw fault(code, data) }
        return (try decode(Chat.self, data), tag)
    }

    /// The reply once there's more of it than `after` (or `tabsRev` advances), which can take the host 20 seconds. nil: it's no longer there.
    static func turn(_ h: Host, _ id: String, tab: String? = nil, after: Int, tabsRev: Int? = nil) async throws(Trouble) -> Turn? {
        var items = [URLQueryItem(name: "after", value: "\(after)")]
        if let tab { items.append(.init(name: "tab", value: tab)) }
        if let tabsRev { items.append(.init(name: "tabs_rev", value: "\(tabsRev)")) }
        let (code, data, _) = try await call("GET", h.url.appending(path: "v1/chief/turns/\(id)").appending(queryItems: items), token: h.token, secs: 40)
        if code == 404 { return nil }
        guard code == 200 else { throw fault(code, data) }
        return try decode(Turn.self, data)
    }

    /// Add a new Chief chat tab on `h`.
    static func addChatTab(_ h: Host, title: String? = nil) async throws(Trouble) -> (tab: ChatTab, tabs: [ChatTab], rev: Int) {
        struct Created: Decodable {
            struct RawTab: Decodable { let id: String, title: String }
            let tab: RawTab, tabs: [RawTab], rev: Int?
        }
        let body: [String: String] = title.map { ["title": $0] } ?? [:]
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/chief/tabs"), token: h.token, body: body)
        guard code == 200 else { throw fault(code, data) }
        let c = try decode(Created.self, data)
        let tab = ChatTab(id: c.tab.id, title: c.tab.title, running: false, asking: false, reply_at: 0)
        let list = c.tabs.map { ChatTab(id: $0.id, title: $0.title, running: false, asking: false, reply_at: 0) }
        return (tab, list, c.rev ?? 0)
    }

    /// Close a Chief chat tab on `h`.
    static func closeChatTab(_ h: Host, _ tabID: String) async throws(Trouble) -> (tabs: [ChatTab], rev: Int) {
        struct Closed: Decodable {
            struct RawTab: Decodable { let id: String, title: String }
            let tabs: [RawTab], rev: Int?
        }
        let (code, data, _) = try await call("DELETE", h.url.appending(path: "v1/chief/tabs/\(tabID)"), token: h.token, secs: 30)
        guard code == 200 else { throw fault(code, data) }
        let c = try decode(Closed.self, data)
        return (c.tabs.map { ChatTab(id: $0.id, title: $0.title, running: false, asking: false, reply_at: 0) }, c.rev ?? 0)
    }

    /// Reorder Chief chat tabs on `h`.
    static func reorderChatTabs(_ h: Host, order: [String]) async throws(Trouble) -> (tabs: [ChatTab], rev: Int) {
        struct Reordered: Decodable {
            struct RawTab: Decodable { let id: String, title: String }
            let tabs: [RawTab], rev: Int?
        }
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/chief/tabs/reorder"), token: h.token, body: ["order": order])
        guard code == 200 else { throw fault(code, data) }
        let c = try decode(Reordered.self, data)
        return (c.tabs.map { ChatTab(id: $0.id, title: $0.title, running: false, asking: false, reply_at: 0) }, c.rev ?? 0)
    }

    /// Fork an existing Chief chat tab on `h`, copying its context and conversation history into a new tab.
    static func forkChatTab(_ h: Host, from sourceID: String, title: String? = nil) async throws(Trouble) -> (tab: ChatTab, tabs: [ChatTab], rev: Int) {
        struct Forked: Decodable {
            struct RawTab: Decodable { let id: String, title: String }
            let tab: RawTab, tabs: [RawTab], rev: Int?
        }
        var body: [String: String] = ["from": sourceID]
        if let title { body["title"] = title }
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/chief/tabs/fork"), token: h.token, body: body)
        guard code == 200 else { throw fault(code, data) }
        let c = try decode(Forked.self, data)
        let tab = ChatTab(id: c.tab.id, title: c.tab.title, running: false, asking: false, reply_at: 0)
        let list = c.tabs.map { ChatTab(id: $0.id, title: $0.title, running: false, asking: false, reply_at: 0) }
        return (tab, list, c.rev ?? 0)
    }

    /// "send", "decide", "stop" or "clear". nil once it's done, else why not. Starting Chief can take the host a while.
    static func chief(_ h: Host, _ op: String, _ body: any Encodable & Sendable = [String: String]()) async throws(Trouble) -> String? {
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/chief/\(op)"), token: h.token, body: body, secs: 30)
        if code == 200 { return nil }
        guard let f = try? JSONDecoder().decode(Fault.self, from: data), f.did != nil else { throw fault(code, data) }
        return f.why ?? "Chief didn't take that."
    }

    private static func page<T: Decodable>(_: T.Type, _ h: Host, _ path: String, _ etag: String?, _ secs: TimeInterval = usual) async throws(Trouble) -> (T, etag: String?)? {
        let (code, data, tag) = try await call("GET", h.url.appending(path: path), token: h.token, etag: etag, secs: secs)
        if code == 304 { return nil }
        guard code == 200 else { throw fault(code, data) }
        return (try decode(T.self, data), tag)
    }

    /// Safe to send again: the same answer from this phone is recorded once.
    static func answer(_ h: Host, _ q: Question, _ answer: String) async throws(Trouble) -> Outcome {
        try await self.answer(h, id: q.id, seen: q.seen, answer)
    }

    /// Sends an answer using the `id` and `seen` shown on screen or in a widget.
    static func answer(_ h: Host, id: String, seen: String, _ answer: String, retryLost: Bool = false) async throws(Trouble) -> Outcome {
        let clean = id.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, clean != ".", clean != ".." else { throw Trouble.refused("That question isn't valid.") }
        let url = h.url.appending(component: "v1").appending(component: "questions").appending(component: clean).appending(component: "answer")
        let (code, data, _) = try await call("POST", url, token: h.token, body: ["seen": seen, "answer": answer], retryLost: retryLost)
        let f = try? JSONDecoder().decode(Fault.self, from: data)
        switch f?.did {
        case "changed": return .changed
        case "held": return .held(f?.why ?? "This one is answered on your Mac.")
        case "stale", "gone": return .closed
        case "tick" where code == 200: return .recorded
        case "chief" where code == 200: return .passed
        default: throw fault(code, data)
        }
    }

    /// Each host's open questions, asked all at once; nil for one that didn't answer. `first`: the host that matters here, by this
    /// phone's id there. The others get 3 seconds, so one that's off doesn't hold it up.
    static func questions(_ hosts: [Host], first: String? = nil) async -> [(host: Host, questions: [Question]?)] {
        await withTaskGroup(of: (Host, [Question]?).self) { group in
            for h in hosts { group.addTask { (h, (try? await questions(h, etag: nil, secs: first == nil || first == h.device ? usual : 3))?.questions) } }
            return await group.reduce(into: []) { $0.append(($1.0, $1.1)) }
        }
    }

    static func away(_ h: Host) async throws(Trouble) -> Away {
        let (code, data, _) = try await call("GET", h.url.appending(path: "v1/away"), token: h.token)
        guard code == 200 else { throw fault(code, data) }
        return try decode(Away.self, data)
    }

    /// What stands there now: `new`, or a later edit.
    static func setAway(_ h: Host, _ new: Away) async throws(Trouble) -> Away {
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/away"), token: h.token, body: new)
        guard code == 200 else { throw fault(code, data) }
        return try decode(Away.self, data)
    }

    /// Where the host's pushes go. An empty token stops them.
    struct PushTarget: Encodable, Sendable { let token: String, topic: String, sandbox: Bool }
    static func push(_ h: Host, to target: PushTarget) async throws(Trouble) {
        let (code, data, _) = try await call("POST", h.url.appending(path: "v1/device/push"), token: h.token, body: target)
        guard code == 200 else { throw fault(code, data) }
    }

    static func unpair(_ h: Host) async throws(Trouble) {
        let (code, data, _) = try await call("DELETE", h.url.appending(path: "v1/device"), token: h.token)
        guard code == 200 || code == 401 else { throw fault(code, data) }
    }
}
