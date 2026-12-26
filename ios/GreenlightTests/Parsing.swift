import Darwin
import Foundation
import Security
import Testing
@testable import Greenlight

/// Minimal real HTTP/1.1 listener on 127.0.0.1 for testing API and Store against real sockets.
private final class LocalHTTP: @unchecked Sendable {
    struct Req: Sendable { let method: String, path: String, auth: String?, body: Data }
    struct Resp: Sendable {
        let status: Int, headers: [(String, String)], body: Data
        static func json(_ status: Int, _ text: String, headers: [(String, String)] = []) -> Resp {
            Resp(status: status, headers: [("Content-Type", "application/json")] + headers, body: Data(text.utf8))
        }
    }

    private let fd: Int32
    let port: Int
    private let lock = NSLock()
    private var _requests: [Req] = []
    private let board: Bool
    private let handler: @Sendable (Req) -> Resp, loft: @Sendable (Req) -> Resp
    var url: URL { URL(string: "http://127.0.0.1:\(port)")! }
    var requests: [Req] { lock.withLock { _requests } }

    /// loft: what it says of its goals. `board`: it has a Center, and `handler` answers for it too. Most of these hosts only have questions.
    init(loft: @escaping @Sendable (Req) -> Resp = { _ in .json(404, "{}") }, board: Bool = false, _ handler: @escaping @Sendable (Req) -> Resp) throws {
        (self.board, self.handler, self.loft) = (board, handler, loft)
        let s = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        precondition(s >= 0)
        var one: Int32 = 1
        setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        precondition(bound == 0 && Darwin.listen(s, 16) == 0)
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.getsockname(s, $0, &len) }
        }
        self.fd = s
        self.port = Int(UInt16(bigEndian: addr.sin_port))
        Thread.detachNewThread { [weak self] in self?.acceptLoop() }
    }

    func stop() { Darwin.shutdown(fd, SHUT_RDWR); Darwin.close(fd) }

    private func acceptLoop() {
        while true {
            let c = Darwin.accept(fd, nil, nil)
            if c < 0 { break }
            Thread.detachNewThread { [weak self] in self?.serve(c) }
        }
    }

    private func serve(_ c: Int32) {
        defer { Darwin.close(c) }
        var raw = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        let sep = Data("\r\n\r\n".utf8)
        var headerEnd: Data.Index?
        while headerEnd == nil {
            let n = Darwin.read(c, &buf, buf.count)
            if n <= 0 { return }
            raw.append(contentsOf: buf[0..<n])
            headerEnd = raw.range(of: sep)?.upperBound
        }
        guard let end = headerEnd else { return }
        let headStr = String(decoding: raw[..<end], as: UTF8.self)
        let lines = headStr.split(separator: "\r\n", omittingEmptySubsequences: false)
        let parts = lines.first?.split(separator: " ") ?? []
        guard parts.count >= 2 else { return }
        var contentLen = 0, auth: String?
        for line in lines.dropFirst() {
            if let colon = line.firstIndex(of: ":") {
                let k = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
                let v = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                if k == "content-length" { contentLen = Int(v) ?? 0 }
                if k == "authorization" { auth = v }
            }
        }
        var body = Data(raw[end...])
        while body.count < contentLen {
            let n = Darwin.read(c, &buf, buf.count)
            if n <= 0 { break }
            body.append(contentsOf: buf[0..<n])
        }
        let req = Req(method: String(parts[0]), path: String(parts[1]), auth: auth, body: body)
        lock.withLock { _requests.append(req) }
        let resp = req.path.hasPrefix("/v1/loft") ? loft(req) : req.path == "/v1/center" && !board ? .json(404, "{}") : handler(req)
        var head = "HTTP/1.1 \(resp.status) OK\r\nContent-Length: \(resp.body.count)\r\nConnection: close\r\n"
        for (k, v) in resp.headers { head += "\(k): \(v)\r\n" }
        head += "\r\n"
        var out = Data(head.utf8)
        out.append(resp.body)
        out.withUnsafeBytes { ptr in
            guard let base = ptr.baseAddress else { return }
            var sent = 0
            while sent < out.count {
                let w = Darwin.write(c, base.advanced(by: sent), out.count - sent)
                if w <= 0 { break }
                sent += w
            }
        }
    }
}

private final class StubVault: HostVault, @unchecked Sendable {
    private let lock = NSLock()
    var loadResult: Result<[Host], Vault.LoadError>
    var saveAllowed = true
    var saved: [[Host]] = []

    init(_ loadResult: Result<[Host], Vault.LoadError>) { self.loadResult = loadResult }
    func load() -> Result<[Host], Vault.LoadError> { lock.withLock { loadResult } }
    func save(_ hosts: [Host]) -> Bool {
        lock.withLock {
            guard saveAllowed else { return false }
            saved.append(hosts)
            loadResult = .success(hosts)
            return true
        }
    }
}

private actor AsyncGate {
    private var entered = 0
    private var waiters: [CheckedContinuation<Void, Never>] = []
    private var permits = 0
    private var blocked: [@Sendable () -> Void] = []

    /// Called ONLY from LocalHTTP's background socket thread, never on @MainActor.
    nonisolated func blockRequest() {
        let sem = DispatchSemaphore(value: 0)
        Task { await self.arrive { sem.signal() } }
        sem.wait()
    }

    private func arrive(_ wake: @escaping @Sendable () -> Void) {
        if !waiters.isEmpty { waiters.removeFirst().resume() } else { entered += 1 }
        if permits > 0 { permits -= 1; wake() } else { blocked.append(wake) }
    }

    func waitEntered() async {
        if entered > 0 { entered -= 1; return }
        await withCheckedContinuation { waiters.append($0) }
    }

    func open() {
        if !blocked.isEmpty { blocked.removeFirst()() } else { permits += 1 }
    }
}

private final class Counter: @unchecked Sendable {
    private let lock = NSLock()
    private var n = 0
    func next() -> Int { lock.withLock { n += 1; return n } }
}

private func goalJSON(_ id: String, _ kind: String, asks: [String] = [], parts: [String]? = nil) -> String {
    let more = parts.map { #","parts":[\#($0.joined(separator: ","))]"# } ?? ""
    return #"{"id":"\#(id)","title":"\#(id)","kind":"\#(kind)","say":"S","progress":{"done":0,"of":0,"unit":"steps"},"driven":0,"live":1,"moved":0,"asks":[\#(asks.map { "\"\($0)\"" }.joined(separator: ","))]\#(more)}"#
}

private func loftJSON(_ goals: [String]) -> LocalHTTP.Resp {
    .json(200, #"{"goals":[\#(goals.joined(separator: ","))],"shipped":[],"decided":[],"confidence":"bold","scanned":1}"#)
}

private func questionJSON(id: String = "q-1", seen: String = "v1", text: String = "Run it?") -> String {
    #"{"id":"\#(id)","seen":"\#(seen)","question":"\#(text)","asked":1700000000,"workspace":"fix","goal":"","options":[{"label":"Retry it","does":"Runs again","held":null}]}"#
}

@Suite struct Parsing {
    @Test func aPairingLinkGivesItsAddressAndCode() throws {
        let link = try #require(PairLink(URL(string: "greenlight://pair?url=https%3A%2F%2Fstudio.example.ts.net%3A8443&code=ABCDEFGHJK")!))
        #expect(link.url.absoluteString == "https://studio.example.ts.net:8443")
        #expect(link.code == "ABCDEFGHJK")
        #expect(PairLink(in: "Open this:\n\n  greenlight://pair?url=https%3A%2F%2Fa.ts.net&code=X\n\nIt works once.")?.code == "X")
        // uppercase scheme and mixed-case host normalize cleanly
        let upper = try #require(PairLink(URL(string: "GREENLIGHT://PAIR?url=HTTPS%3A%2F%2FStudio.Example.ts.net%3A8443&code=X")!))
        #expect(upper.url.absoluteString == "https://studio.example.ts.net:8443")
        #expect(PairLink(in: "GREENLIGHT://pair?url=https%3A%2F%2FA.ts.net&code=Y")?.url.absoluteString == "https://a.ts.net")
    }

    @Test(arguments: ["greenlight://pair?code=X", "greenlight://pair?url=https%3A%2F%2Fa.ts.net", "greenlight://pair?url=http%3A%2F%2Fa.ts.net&code=X",
                      "greenlight://open?url=https%3A%2F%2Fa.ts.net&code=X", "https://pair?url=https%3A%2F%2Fa.ts.net&code=X"])
    func anyOtherLinkIsRefused(_ link: String) { #expect(PairLink(URL(string: link)!) == nil) }

    /// The token goes to this address with every request, so it is never sent in the clear.
    @Test func onlyHTTPSLeavesThisPhone() {
        #expect(HostAddress.parse(" studio.example.ts.net:8443 ")?.absoluteString == "https://studio.example.ts.net:8443")
        #expect(HostAddress.parse("HTTPS://Studio.Example.ts.net:8443/x?y#z")?.absoluteString == "https://studio.example.ts.net:8443")
        #expect(HostAddress.parse("https://Studio.ts.net") == HostAddress.parse("https://studio.ts.net"))
        #expect(HostAddress.parse("http://127.0.0.1:9") != nil)
        #expect(HostAddress.parse("HTTP://LOCALHOST:9")?.absoluteString == "http://localhost:9")
        for bad in ["http://a.ts.net", "http://127.0.0.1.evil.com", "http://localhost@example.com", "https://me@example.com", "ftp://a.ts.net", "https://", ""] {
            #expect(HostAddress.parse(bad) == nil, "\(bad)")
        }
    }

    @Test func aQuestionReadsWhatTheHostSends() throws {
        let q = try JSONDecoder().decode(Question.self, from: Data("""
            {"id":"a-1","seen":"f","kind":"asked","question":"Which?","asked":1700000000,"workspace":"fix","worktree_id":null,"goal":"","step":null,"mr":null,
             "typed_held":"On the Mac.","options":[{"label":"A","does":"","held":null},{"label":"B","does":"x","held":"On the Mac."}]}
            """.utf8))
        #expect(q.about == "fix")
        #expect(q.options.map(\.held) == [nil, "On the Mac."])
    }

    @Test func theLoftReadsWhatTheHostSends() throws {
        let page = try JSONDecoder().decode(LoftPage.self, from: Data("""
            {"goals":[{"id":"shop #1","title":"Make it fast","kind":"needs","say":"Waiting on your answer","progress":{"done":2,"of":5,"unit":"parts"},"driven":1,"live":3,"moved":5,"asks":["a-1"]},
                      {"id":"shop x","title":"X","kind":"a later word","say":"Nobody is on it","progress":{"done":0,"of":0,"unit":"steps"},"driven":0,"live":1,"moved":0,"asks":[]}],
             "shipped":[{"id":"shop #2","title":"Docs","at":1700000000}],"decided":[{"what":"W","why":"","goal":"X","workspace":"x","at":1700000000}],"confidence":"bold","scanned":null}
            """.utf8))
        #expect(page.goals.map(\.kind) == [.needs, .quiet])
        #expect(page.goals.map(\.detail) == ["Waiting on your answer. 2 of 5 parts done", "Nobody is on it"])
    }

    @Test func aSuggestionOnlyTheMacMayGiveIsNotOffered() throws {
        func question(_ held: String) throws -> Question {
            try JSONDecoder().decode(Question.self, from: Data("""
                {"id":"a-1","seen":"f","question":"Which?","asked":1,"options":[{"label":"Retry it","does":"","held":null},{"label":"Merge it","does":"","held":\(held)}],
                 "suggest":{"choice":"Merge it","agree":8,"count":9}}
                """.utf8))
        }
        #expect(try question("null").offered?.choice == "Merge it")
        #expect(try question(#""On the Mac.""#).offered == nil)
    }

    @Test @MainActor func theHeadingNeverSaysLessThanTheGoalsUnderIt() async throws {
        func heading(_ kinds: [String], down: Bool = false, asked: String = "") async throws -> String {
            let goals = kinds.enumerated().map { goalJSON("g\($0)", $1) }
            let srv = try LocalHTTP(loft: { _ in loftJSON(goals) }) { _ in down ? .json(503, "{}") : .json(200, #"{"questions":[\#(asked)]}"#) }
            defer { srv.stop() }
            let store = Store(vault: StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])), every: .seconds(600))
            await store.refresh()
            return Loft.title(store)
        }
        #expect(try await heading(["needs", "track"]) == "One goal needs you")  // with no question of its own
        #expect(try await heading(["needs", "needs"]) == "2 goals need you")
        #expect(try await heading(["needs", "off", "move"]) == "One goal ready for you")
        #expect(try await heading(["needs"], down: true) == "One goal needs you")
        #expect(try await heading(["needs"], asked: questionJSON()) == "One answer needed")
        #expect(try await heading(["track"], down: true) == "No questions that it knows of")
        #expect(try await heading(["track", "quiet"]) == "Nothing needs you")
    }

    @Test @MainActor func aSlowBoardNeverHoldsUpAQuestion() async throws {
        let gate = AsyncGate(), polls = Counter()
        let srv = try LocalHTTP(loft: { _ in gate.blockRequest(); return loftJSON([goalJSON("g", "track")]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-\(polls.next())"))]}"#)
        }
        defer { srv.stop() }
        let store = Store(vault: StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])), every: .milliseconds(20))
        let follow = Task { await store.follow() }
        await gate.waitEntered()
        for _ in 0..<500 where store.asked.first.map({ $0.q.id == "q-1" }) ?? true { try await Task.sleep(for: .milliseconds(10)) }
        #expect(!store.asked.isEmpty && store.asked.first?.q.id != "q-1", "questions stopped while the board was being read")
        #expect(store.goals.isEmpty)
        await gate.open()
        for _ in 0..<500 where store.goals.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        #expect(store.goals.map(\.id) == ["g"])
        follow.cancel()
        for _ in 0..<5 { await gate.open() }  // the next poll may be waiting
        await follow.value
    }

    @Test @MainActor func oneSilentHostKeepsNoGoalsBack() async throws {
        let gate = AsyncGate()
        let fast = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "track")]) }) { _ in .json(200, #"{"questions":[]}"#) }
        let slow = try LocalHTTP(loft: { _ in gate.blockRequest(); return loftJSON([]) }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { fast.stop(); slow.stop() }
        let store = Store(vault: StubVault(.success([fast, slow].map { Host(url: $0.url, name: "h", token: "t", device: "d") })), every: .seconds(600))
        #expect(store.loadingGoals)
        let t = Task { await store.refresh() }
        await gate.waitEntered()
        for _ in 0..<500 where store.goals.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        #expect(store.goals.map(\.id) == ["g"] && !store.loadingGoals)
        await gate.open()
        await t.value
    }

    @Test @MainActor func lateGoalsNeverComeBackForARevokedHostNorOverNewerOnes() async throws {
        let gate = AsyncGate(), loads = Counter()
        let srv = try LocalHTTP(loft: { _ in
            let n = loads.next()
            if n != 2 { gate.blockRequest() }  // the first and the third are slow
            return loftJSON([goalJSON("g\(n)", "track")])
        }) { req in req.path.hasSuffix("/answer") ? .json(401, "{}") : .json(200, #"{"questions":[\#(questionJSON())]}"#) }
        defer { srv.stop() }
        let store = Store(vault: StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])), every: .seconds(600))
        let first = Task { await store.refresh() }
        await gate.waitEntered()
        await store.refresh()
        await gate.open()
        await first.value
        #expect(store.goals.map(\.id) == ["g2"], "an older reply came last")

        let third = Task { await store.refresh() }
        await gate.waitEntered()
        await store.answer(try #require(store.asked.first), "Retry it")  // the host answers 401: it was revoked
        #expect(store.hosts[0].trouble == .unpaired && store.goals.isEmpty)
        await gate.open()
        await third.value
        #expect(store.goals.isEmpty, "a revoked host's goals came back")
    }

    @Test @MainActor func aGoalHasTheQuestionsAndWorkspacesOfEveryHost() async throws {
        @Sendable func part(_ id: String, _ kind: String) -> String { #"{"id":"\#(id)","name":"n","title":"T","kind":"\#(kind)","say":"S"}"# }
        let one = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "track", asks: ["q-1"], parts: [part("a", "track"), part("b", "done")]), goalJSON("other", "track")]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        let two = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "off", parts: [part("a", "off")])]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-1"))]}"#)  // the same id, about something else
        }
        defer { one.stop(); two.stop() }
        let store = Store(vault: StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })), every: .seconds(600))
        await store.refresh()
        #expect(store.parts("g").map(\.id) == ["a", "b"] && store.parts("g").map(\.kind) == [.off, .done])
        #expect(store.asked(about: "g").map(\.id) == [one.url.absoluteString + "#q-1"])
        #expect(store.parts("other").isEmpty && store.asked(about: "other").isEmpty)  // an older host sends no parts
    }

    @Test @MainActor func aGoalsWorkspaceOpensOnTheHostItCameFrom() async throws {
        @Sendable func part(_ id: String, _ kind: String, _ more: String = #","workspace":"w""#) -> String { #"{"id":"\#(id)","name":"n","title":"T","kind":"\#(kind)","say":"S"\#(more)}"# }
        let one = try LocalHTTP(loft: { _ in loftJSON([goalJSON("other", "track", parts: [part("a", "off")]), goalJSON("g", "track", parts: [part("a", "track"), part("old", "done", "")])]) }) { _ in .json(200, #"{"questions":[]}"#) }
        let two = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "off", parts: [part("a", "off")])]) }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { one.stop(); two.stop() }
        let store = Store(vault: StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })), every: .seconds(600))
        await store.refresh()
        let parts = store.parts("g")
        #expect(parts.map(\.id) == ["a", "old"])
        #expect(store.place(parts[0], of: "g") == Place(host: two.url, id: "w"), "both hosts call it w, and the other goal has the same part")
        #expect(store.place(parts[1], of: "g") == nil, "an older host says no workspace")
    }

    @Test func centerReadsWhatTheHostSends() throws {
        let hex = #"{"id":"x","name":"x","title":"X","project":"shop","ref":"","url":"","state":"%","agent":"idle","next":""}"#
        let board = try JSONDecoder().decode(BoardPage.self, from: Data(#"{"scanned":1,"workspaces":[\#(["done", "a later word", "needs"].map { hex.replacing("%", with: $0) }.joined(separator: ","))]}"#.utf8))
        #expect(board.workspaces.map(\.state) == [.done, .quiet, .needs])
        #expect(board.workspaces.map(\.state.rank).sorted() == [Space.State.needs, .quiet, .done].map(\.rank))

        func page(_ url: String) throws -> SpacePage {
            try JSONDecoder().decode(SpacePage.self, from: Data("""
                {"id":"x","name":"x","title":"X","project":"shop","ref":"#1","url":"\(url)","state":"needs","next":"","goal_text":"G","stages":["Define","Build"],"stage":null,"at":"","do":"D","by":"you","said":"",
                 "ask":{"seen":"f","question":"Q?","typed_held":null,"options":[{"key":"1","label":"Yes","does":"","held":null},{"key":"2","label":"Always","does":"","held":"On the Mac."}]},
                 "agent":{"state":"waiting","type":"claude","since":null},"terminal":true}
                """.utf8))
        }
        let p = try page("https://example.com/pull/1")
        #expect(p.ask?.options.map(\.held) == [nil, "On the Mac."])
        #expect(p.link != nil)
        #expect(try page("javascript:alert(1)").link == nil && page("tel:1").link == nil, "a host can only link to a web page")
    }

    /// The host types an id once: the same words sent again must keep it, other words must not.
    @Test func aMessageIsTheSameOnlyWhenItSaysTheSame() {
        let m = Message(seen: "f", key: nil, text: "go")
        #expect(m.same(Message(seen: "f", key: nil, text: "go")))
        #expect(m.same(Message(seen: nil, key: nil, text: "go")), "the first try may have answered the question")
        for other in [Message(seen: "f", key: "1", text: nil), Message(seen: "f", key: nil, text: "stop")] { #expect(!m.same(other)) }
        let pick = Message(seen: "f", key: "1", text: nil)
        #expect(pick.same(Message(seen: "f", key: "1", text: nil)) && !pick.same(Message(seen: "g", key: "1", text: nil)), "1 is another choice on another question")
    }

    private nonisolated func board(_ spaces: [(id: String, name: String, ref: String, state: String)]) -> String {
        #"{"workspaces":[\#(spaces.map { #"{"id":"\#($0.id)","name":"\#($0.name)","title":"T","project":"shop","ref":"\#($0.ref)","url":"","state":"\#($0.state)","agent":"idle","next":""}"# }.joined(separator: ","))]}"#
    }

    @Test @MainActor func theBoardShowsEveryWorkspaceAndOnePROnTwoHostsOnce() async throws {
        let a = try LocalHTTP(board: true) { req in
            .json(200, req.path == "/v1/center" ? self.board([("a1", "search", "#1", "quiet"), ("a2", "one", "#2", "working"), ("a3", "two", "#2", "quiet"), ("a4", "main", "", "quiet")]) : #"{"questions":[]}"#)
        }
        let b = try LocalHTTP(board: true) { req in .json(200, req.path == "/v1/center" ? self.board([("b1", "search", "#1", "needs"), ("b2", "three", "#2", "needs"), ("b4", "main", "", "quiet")]) : #"{"questions":[]}"#) }
        defer { a.stop(); b.stop() }
        let hosts = [("a", a), ("b", b)].map { Host(url: $0.1.url, name: $0.0, token: "t", device: "d") }
        let store = Store(vault: StubVault(.success(hosts)), every: .seconds(600))
        await store.refresh()
        #expect(store.spots.map(\.space.id) == ["b1", "b2", "a2", "a4", "b4", "a3"], "the more urgent copy of #1; both of one host's on #2, and the other's; two hosts' own main")
    }

    @Test @MainActor func anOlderBoardArrivingLastIsDropped() async throws {
        let gate = AsyncGate(), n = Counter()
        let srv = try LocalHTTP(board: true) { req in
            guard req.path == "/v1/center" else { return .json(200, #"{"questions":[]}"#) }
            if n.next() == 1 { gate.blockRequest(); return .json(200, self.board([("old", "old", "", "quiet")])) }
            return .json(200, self.board([("new", "new", "", "quiet")]))
        }
        defer { srv.stop() }
        let store = Store(vault: StubVault(.success([Host(url: srv.url, name: "s", token: "t", device: "d")])), every: .seconds(600))
        let slow = Task { await store.refresh() }
        await gate.waitEntered()
        await store.refresh()
        await gate.open()
        await slow.value
        #expect(store.spots.map(\.space.id) == ["new"])
    }

    @Test func aSuggestionSaysHowOftenYouPickedIt() {
        #expect(Question.Suggestion(choice: "Retry it", agree: 8, count: 9).words == "Chief suggests “Retry it”. You chose this 8 of 9 times.")
        #expect(Question.Suggestion(choice: "Retry it", agree: nil, count: nil).words == "Chief suggests “Retry it”.")
    }

    @Test func aDayIsTodayYesterdayOrItsName() throws {
        var utc = Calendar(identifier: .gregorian)
        utc.timeZone = .gmt
        utc.locale = Locale(identifier: "en_US")
        let noon = 1_798_027_200.0  // Wednesday 2026-12-23, 12:00 UTC
        #expect([0, 11, 13, 72].map { day(noon - $0 * 3600, now: Date(timeIntervalSince1970: noon), in: utc) } == ["Today", "Today", "Yesterday", "Sunday"])
    }

    @Test func timesReadLikeTheMacAppAndSurviveExtremeTimestamps() {
        let now = Date(timeIntervalSince1970: 1_000_000)
        #expect([5, 61, 7300, 200_000].map { ago(now.addingTimeInterval(-$0), now: now) } == ["just now", "1m ago", "2h ago", "2d ago"])
        #expect([1, 2, 12].map(Question.count) == ["One answer needed", "Two answers needed", "12 answers needed"])
        // extreme / non-finite timestamps must never trap Int(Double)
        #expect(ago(Date(timeIntervalSince1970: 1e30), now: now) == "just now")
        #expect(ago(Date(timeIntervalSince1970: -1e30), now: now) == "long ago")
        #expect(ago(Date(timeIntervalSince1970: .nan), now: now) == "just now")
    }

    @Test @MainActor func theKeychainKeepsReplacesAndProtectsCorruptItems() async throws {
        let account = "test-" + UUID().uuidString
        let vault = Vault(account: account)
        defer {
            let query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account]
            SecItemDelete(query as CFDictionary)
        }
        #expect(vault.load() == .success([]))
        let a = Host(url: URL(string: "https://a.ts.net")!, name: "a", token: "1", device: "d"), b = Host(url: URL(string: "https://b.ts.net")!, name: "b", token: "2", device: "d")
        #expect(vault.save([a]) && vault.save([a, b]))
        #expect(vault.load() == .success([a, b]))
        #expect(vault.save([]) && vault.load() == .success([]))

        // Corrupt bytes in Keychain must report .corrupt and Store.pair must refuse to overwrite them
        let rawCorrupt = Data("not-valid-json{".utf8)
        let query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account]
        #expect(SecItemUpdate(query as CFDictionary, [kSecValueData: rawCorrupt] as CFDictionary) == errSecSuccess)
        #expect(vault.load() == .failure(.corrupt))

        let store = Store(vault: vault, every: .seconds(600))
        #expect(store.vaultError == .corrupt)
        let link = try #require(PairLink(url: URL(string: "http://127.0.0.1:9")!, code: "ABCDE-FGHJK"))
        do {
            try await store.pair(link, phone: "iPhone")
            Issue.record("pair should have refused to overwrite a corrupt vault")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        var out: CFTypeRef?
        #expect(SecItemCopyMatching(query.merging([kSecReturnData: true]) { $1 } as CFDictionary, &out) == errSecSuccess)
        #expect((out as? Data) == rawCorrupt)
    }

    @Test func apiRefusesRedirectsWithoutLeakingToken() async throws {
        let target = try LocalHTTP { _ in .json(200, #"{"questions":[]}"#) }
        defer { target.stop() }
        let targetURL = target.url.appending(path: "leaked").absoluteString
        let srv = try LocalHTTP { _ in
            LocalHTTP.Resp(status: 302, headers: [("Location", targetURL)], body: Data())
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "redir", token: "secret-tok", device: "d")
        do {
            _ = try await API.questions(host, etag: nil)
            Issue.record("302 redirect should have been refused")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        #expect(srv.requests.count == 1)
        #expect(target.requests.isEmpty, "redirect target must never be contacted or receive Bearer token")
    }

    @Test func apiAnswerOnlyAcceptsTickOn200() async throws {
        let count = Counter()
        let srv = try LocalHTTP { _ in
            switch count.next() {
            case 1: return .json(200, #"{"did":"rejected"}"#)
            case 2: return .json(200, "not-json")
            default: return .json(200, #"{"did":"tick"}"#)
            }
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "s", token: "t", device: "d")
        let q = Question(id: "q-1", seen: "v1", question: "?", asked: 1, workspace: nil, goal: nil, options: [])
        do {
            _ = try await API.answer(host, q, "Yes")
            Issue.record("unknown did on 200 must not be treated as recorded")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        do {
            _ = try await API.answer(host, q, "Yes")
            Issue.record("malformed JSON on 200 must not be treated as recorded")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        let ok = try await API.answer(host, q, "Yes")
        #expect(ok == .recorded)
    }

    @Test @MainActor func storeRefreshesDiscardOutOfOrderAndApplyAnswer401Immediately() async throws {
        let gate1 = AsyncGate()
        let count = Counter()
        let srv = try LocalHTTP { req in
            if req.path == "/v1/questions" {
                let n = count.next()
                if n == 1 {
                    gate1.blockRequest()
                    return .json(200, #"{"questions":[\#(questionJSON(id: "q-old", seen: "old", text: "Stale question"))]}"#)
                }
                if n == 2 {
                    return .json(200, #"{"questions":[\#(questionJSON(id: "q-new", seen: "new", text: "Fresh question"))]}"#)
                }
                return .json(401, #"{"error":"unpaired"}"#)
            }
            return .json(401, #"{"error":"unpaired"}"#)
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "tok1", device: "d")
        let store = Store(vault: StubVault(.success([host])), every: .seconds(600))

        // Start slow GET #1, then complete fast GET #2 before releasing GET #1
        let t1 = Task { await store.refresh() }
        await gate1.waitEntered()
        await store.refresh()
        #expect(store.asked.map(\.q.id) == ["q-new"])
        await gate1.open()
        await t1.value
        #expect(store.asked.map(\.q.id) == ["q-new"], "older GET finishing last must not overwrite newer questions")

        // 401 on answer() must immediately mark host unpaired and clear questions without waiting for poll
        let a = try #require(store.asked.first)
        let settled = await store.answer(a, "Retry it")
        #expect(!settled)
        #expect(store.hosts.first?.trouble == .unpaired)
        #expect(store.asked.isEmpty)
    }

    @Test @MainActor func storeChangedHandlesFailedRefreshAndClosedQuestion() async throws {
        let phase = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            let n = phase.next()
            if n == 1 { return .json(200, #"{"questions":[\#(questionJSON(id: "q-1", seen: "v1"))]}"#) }
            if n == 2 { return .json(503, #"{"error":"down"}"#) }  // refresh after .changed fails
            return .json(200, #"{"questions":[]}"#)                // question gone on next refresh
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "tok1", device: "d")
        let store = Store(vault: StubVault(.success([host])), every: .seconds(600))
        await store.refresh()
        let a = try #require(store.asked.first)

        // .changed with failed refresh must mark question stale and NOT claim "This is what it asks now."
        #expect(await store.answer(a, "Retry it") == false)
        #expect(store.isStale(a))
        #expect(store.notes[a.id]?.contains("Couldn't load") == true)
        // Retrying while stale is blocked client-side
        #expect(await store.answer(a, "Retry it") == false)

        // When question disappears between .changed and refresh, treat as settled with no orphaned note
        await store.refresh()
        #expect(store.asked.isEmpty && store.notes.isEmpty && store.staleSeen.isEmpty)

        // Also test .changed when server returns empty list on the follow-up refresh
        let phase2 = Counter()
        let srv2 = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            return phase2.next() == 1 ? .json(200, #"{"questions":[\#(questionJSON(id: "q-2", seen: "v1"))]}"#) : .json(200, #"{"questions":[]}"#)
        }
        defer { srv2.stop() }
        let store2 = Store(vault: StubVault(.success([Host(url: srv2.url, name: "s2", token: "t2", device: "d")])), every: .seconds(600))
        await store2.refresh()
        let a2 = try #require(store2.asked.first)
        #expect(await store2.answer(a2, "Retry it") == true)
        #expect(store2.notes.isEmpty)
        #expect(store2.done?.words == "That was already settled.")
    }

    @Test @MainActor func storeUnpairProtectsSaveFailureAndSlowRepairRaceAndRevokesReplacedToken() async throws {
        let srvFast = try LocalHTTP { req in
            if req.method == "DELETE" { return .json(200, #"{"ok":true}"#) }
            if req.method == "POST" && req.path == "/v1/pair" { return .json(200, #"{"token":"tok-2","name":"fast","device":"d"}"#) }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srvFast.stop() }

        // 1. Slow unpair while user re-pairs same URL must not delete the new pairing
        let raceGate = AsyncGate()
        let deleteCount = Counter()
        let raceSrv = try LocalHTTP { req in
            if req.method == "DELETE" && req.auth == "Bearer tok-a" {
                if deleteCount.next() == 1 { raceGate.blockRequest() }
                return .json(200, #"{"ok":true}"#)
            }
            if req.method == "POST" && req.path == "/v1/pair" { return .json(200, #"{"token":"tok-b","name":"studio","device":"d"}"#) }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { raceSrv.stop() }
        let hostA = Host(url: raceSrv.url, name: "studio", token: "tok-a", device: "d")
        let raceVault = StubVault(.success([hostA]))
        let raceStore = Store(vault: raceVault, every: .seconds(600))
        let slowUnpair = Task { await raceStore.unpair(hostA) }
        await raceGate.waitEntered()
        // Pair a new token for the same URL while slowUnpair's DELETE is still in flight
        try await raceStore.pair(PairLink(url: raceSrv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        await raceGate.open()
        _ = await slowUnpair.value
        #expect(raceStore.hosts.map(\.host.token) == ["tok-b"], "stale unpair must never remove the replacement pairing")

        // 2. Save failure on unpair must keep host in memory and return .notSaved (not .untold)
        let saveVault = StubVault(.success([Host(url: srvFast.url, name: "fast", token: "tok-1", device: "d")]))
        let saveStore = Store(vault: saveVault, every: .seconds(600))
        saveVault.saveAllowed = false
        let res = await saveStore.unpair(saveStore.hosts[0].host)
        #expect(res == .notSaved)
        #expect(saveStore.hosts.count == 1)
        let there = Place(host: srvFast.url, id: "w"), elsewhere = Place(host: raceSrv.url, id: "w")
        saveStore.drafts = [there: Draft(words: "Add a test"), elsewhere: Draft(words: "Kept")]
        #expect(saveStore.hostNotice?.contains("couldn't remove") == true)

        // 3. Re-pairing an already paired URL revokes the old token on the server
        saveVault.saveAllowed = true
        try await saveStore.pair(PairLink(url: srvFast.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        #expect(srvFast.requests.contains { $0.method == "DELETE" && $0.auth == "Bearer tok-1" })
        #expect(saveStore.hosts.map(\.host.token) == ["tok-2"])
        #expect(saveStore.drafts.keys.map(\.host) == [raceSrv.url], "to the host this is a new phone, so a message begun as the old one could be typed twice")
        saveStore.drafts[there] = Draft(words: "Add a test")
        _ = await saveStore.unpair(saveStore.hosts[0].host)
        #expect(saveStore.hosts.isEmpty && saveStore.drafts.keys.map(\.host) == [raceSrv.url])

        // 4. Consecutive identical done notices have distinct IDs so .task(id:) restarts
        let n1 = Store.Notice(words: "Answered: Retry it")
        let n2 = Store.Notice(words: "Answered: Retry it")
        #expect(n1.id != n2.id)

        // 5. Unavailable vault refuses pair until reloadVault() recovers
        let lockedVault = StubVault(.failure(.unavailable))
        let lockedStore = Store(vault: lockedVault, every: .seconds(600))
        #expect(lockedStore.vaultError == .unavailable)
        do {
            try await lockedStore.pair(PairLink(url: srvFast.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
            Issue.record("pair must refuse when vault is unavailable")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        lockedVault.loadResult = .success([Host(url: srvFast.url, name: "fast", token: "tok-old", device: "d")])
        #expect(lockedStore.reloadVault())
        #expect(lockedStore.vaultError == nil && lockedStore.hosts.count == 1)
    }
}
