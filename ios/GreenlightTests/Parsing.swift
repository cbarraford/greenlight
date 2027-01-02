import Darwin
import Foundation
import Security
import struct SwiftUI.AppStorage
import Testing
import UserNotifications
@testable import Greenlight

/// Minimal real HTTP/1.1 listener on 127.0.0.1 for testing API and Store against real sockets.
final class LocalHTTP: @unchecked Sendable {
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
    private let handler: @Sendable (Req) -> Resp, loft: @Sendable (Req) -> Resp, runway: @Sendable (Req) -> Resp
    var url: URL { URL(string: "http://127.0.0.1:\(port)")! }
    var requests: [Req] { lock.withLock { _requests } }

    /// loft/runway: what it says of its goals and Runway. `board`: it has a Center, and `handler` answers for it too. Most of these hosts only have questions.
    init(loft: @escaping @Sendable (Req) -> Resp = { _ in .json(404, "{}") }, runway: @escaping @Sendable (Req) -> Resp = { _ in .json(404, "{}") }, board: Bool = false, _ handler: @escaping @Sendable (Req) -> Resp) throws {
        (self.board, self.handler, self.loft, self.runway) = (board, handler, loft, runway)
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
        let resp = req.path.hasPrefix("/v1/loft") ? loft(req) : req.path == "/v1/runway" ? runway(req) : req.path == "/v1/center" && !board ? .json(404, "{}") : handler(req)
        if resp.status == 0 { return }  // the connection ends with no answer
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

/// A store that polls only when told, and remembers nothing from another test.
@MainActor func testStore(_ vault: any HostVault, every: Duration = .seconds(600)) -> Store {
    Store(vault: vault, known: Known(name: "test-" + UUID().uuidString), every: every)
}

final class StubVault: HostVault, @unchecked Sendable {
    private let lock = NSLock()
    var loadResult: Result<[Host], Vault.LoadError>
    var saveAllowed = true
    var clearAllowed = true
    var saved: [[Host]] = []
    private var _clearCalls = 0
    var clearCalls: Int { lock.withLock { _clearCalls } }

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
    func clear() -> Bool {
        lock.withLock {
            _clearCalls += 1
            guard clearAllowed else { return false }
            loadResult = .success([])
            return true
        }
    }
}

private struct GateTimeout: Error {}

final class AsyncGate: @unchecked Sendable {
    private let lock = NSLock()
    private var entered = 0
    private var waiters: [(id: UUID, cont: CheckedContinuation<Void, any Error>)] = []
    private var permits = 0
    private var blocked: [(id: UUID, sem: DispatchSemaphore)] = []
    private var closed = false
    private var _timedOut = false
    var timedOut: Bool { lock.withLock { _timedOut } }

    /// Called ONLY from LocalHTTP's background socket thread, never on @MainActor.
    func blockRequest(timeout: DispatchTimeInterval = .seconds(10)) {
        let id = UUID()
        let sem = DispatchSemaphore(value: 0)
        let shouldWait: Bool = lock.withLock {
            if !waiters.isEmpty {
                waiters.removeFirst().cont.resume()
            } else {
                entered += 1
            }
            if closed || permits > 0 {
                if !closed { permits -= 1 }
                return false
            }
            blocked.append((id, sem))
            return true
        }
        guard shouldWait else { return }
        if sem.wait(timeout: .now() + timeout) == .timedOut {
            lock.withLock {
                if let i = blocked.firstIndex(where: { $0.id == id }) {
                    blocked.remove(at: i)
                    if !closed { _timedOut = true }
                }
            }
        }
    }

    func waitEntered(timeout: Duration = .seconds(10)) async throws {
        let immediate: Bool = lock.withLock {
            if entered > 0 { entered -= 1; return true }
            return false
        }
        if immediate { return }
        let id = UUID()
        let timer = Task {
            try? await Task.sleep(for: timeout)
            self.failWaiter(id)
        }
        defer { timer.cancel() }
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { cont in
                lock.withLock {
                    if entered > 0 {
                        entered -= 1
                        cont.resume()
                    } else if closed {
                        cont.resume(throwing: GateTimeout())
                    } else {
                        waiters.append((id, cont))
                    }
                }
            }
        } onCancel: {
            self.failWaiter(id)
        }
    }

    private func failWaiter(_ id: UUID) {
        let cont: CheckedContinuation<Void, any Error>? = lock.withLock {
            guard let i = waiters.firstIndex(where: { $0.id == id }) else { return nil }
            return waiters.remove(at: i).cont
        }
        cont?.resume(throwing: GateTimeout())
    }

    func open() {
        let sem: DispatchSemaphore? = lock.withLock {
            if !blocked.isEmpty { return blocked.removeFirst().sem }
            permits += 1
            return nil
        }
        sem?.signal()
    }

    /// Release all blocked socket threads and waiters cleanly during test teardown.
    func openAll() {
        let (sems, conts): ([DispatchSemaphore], [CheckedContinuation<Void, any Error>]) = lock.withLock {
            closed = true
            let s = blocked.map(\.sem)
            blocked.removeAll()
            let c = waiters.map(\.cont)
            waiters.removeAll()
            return (s, c)
        }
        for s in sems { s.signal() }
        for c in conts { c.resume(throwing: GateTimeout()) }
    }
}

final class Counter: @unchecked Sendable {
    private let lock = NSLock()
    private var n = 0
    func next() -> Int { lock.withLock { n += 1; return n } }
}

private func goalJSON(_ id: String, _ kind: String, asks: [String] = [], parts: [String]? = nil, progress: (Int, Int, String) = (0, 0, "steps"), driven: Int = 0) -> String {
    let more = parts.map { #","parts":[\#($0.joined(separator: ","))]"# } ?? ""
    return #"{"id":"\#(id)","title":"\#(id)","kind":"\#(kind)","say":"S","progress":{"done":\#(progress.0),"of":\#(progress.1),"unit":"\#(progress.2)"},"driven":\#(driven),"moved":0,"asks":[\#(asks.map { "\"\($0)\"" }.joined(separator: ","))]\#(more)}"#
}

private func partJSON(_ id: String, _ kind: String, workspace: String, driven: Bool = false) -> String {
    #"{"id":"\#(id)","title":"T","kind":"\#(kind)","say":"S","workspace":"\#(workspace)","driven":\#(driven)}"#
}

private func loftJSON(_ goals: [String], shipped: String = "", decided: String = "") -> LocalHTTP.Resp {
    .json(200, #"{"goals":[\#(goals.joined(separator: ","))],"shipped":[\#(shipped)],"decided":[\#(decided)],"confidence":"bold"}"#)
}

/// How long since it was first asked.
private final class First: @unchecked Sendable {
    private let lock = NSLock()
    private var at: Date?
    func age() -> TimeInterval { lock.withLock { let was = at ?? .now; at = was; return Date.now.timeIntervalSince(was) } }
}

func questionJSON(id: String = "q-1", seen: String = "v1", text: String = "Run it?") -> String {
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
        // Debug policy allows loopback HTTP for tests; Release policy (allowLoopbackHTTP: false) rejects it
        #expect(HostAddress.parse("http://127.0.0.1:9", allowLoopbackHTTP: true) != nil)
        #expect(HostAddress.parse("HTTP://LOCALHOST:9", allowLoopbackHTTP: true)?.absoluteString == "http://localhost:9")
        #expect(HostAddress.parse("http://127.0.0.1:9", allowLoopbackHTTP: false) == nil)
        #expect(HostAddress.parse("http://localhost:9", allowLoopbackHTTP: false) == nil)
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

    @Test func chiefsRepliesReadWhatTheHostSends() throws {
        let page = try JSONDecoder().decode(API.Chat.self, from: Data("""
            {"messages":[{"id":"d:1","kind":"you","text":"Hi","at":1700000000,"about":"","lost":null,"decided":null,"reply":
              {"turn":"0a","rev":4,"state":"running","text":"Looking","status":"Reading","steps":[{"title":"Read the board","ok":null}],"options":["Yes"],
               "approvals":[{"id":"b1","tool":"Bash","what":"ls","held":false}]}},
             {"id":"d:2","kind":"you","text":"Hi","at":1700000001,"about":"","lost":"unsure","decided":null,"why":"Nothing ran.","reply":null}]}
            """.utf8))
        #expect(page.messages[0].reply?.over == false && page.messages[0].reply?.approvals.first?.what == "ls")
        #expect(page.messages[1].lost == "unsure" && page.messages[1].why == "Nothing ran." && page.messages[0].why == nil && page.messages[1].reply == nil)
    }

    @Test func chiefsWordsKeepTheirShape() {
        #expect(Prose.blocks("# Now\nOne\ntwo\n\n- a\n2. b\n```sh\nls -l\n\nx\n```\nend") ==
            [.heading("Now"), .words("One\ntwo"), .item("•", "a"), .item("2.", "b"), .code("ls -l\n\nx"), .words("end")])
        #expect(Prose.blocks("still ```\n```\nhalf") == [.words("still ```"), .code("half")])
        #expect(Prose.inline("[a](https://example.com) [b](javascript:x)").runs.compactMap(\.link?.scheme) == ["https"])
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
            let srv = try LocalHTTP(loft: { _ in loftJSON(goals) }) { _ in down ? .json(404, "{}") : .json(200, #"{"questions":[\#(asked)]}"#) }
            defer { srv.stop() }
            let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])))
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

    /// A goal can need you with no question sent, so an empty list of questions alone is no all-clear.
    @Test @MainActor func theHeadingWaitsForTheGoalsAndSaysWhenTheyDoNotLoad() async throws {
        let gate = AsyncGate(), loads = Counter()
        let srv = try LocalHTTP(loft: { _ in
            if loads.next() == 1 { gate.blockRequest(); return .json(500, "{}") }
            return loftJSON([])
        }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { gate.openAll(); srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])))
        let first = Task { await store.refresh() }
        try await gate.waitEntered()
        for _ in 0..<500 where store.loading { try await Task.sleep(for: .milliseconds(10)) }
        #expect(!store.loading && Loft.title(store) == "Checking your hosts")
        gate.open()
        await first.value
        #expect(Loft.title(store) == "No questions that it knows of")
        await store.refresh()
        #expect(Loft.title(store) == "Nothing needs you")
    }

    @Test @MainActor func aSlowBoardNeverHoldsUpAQuestion() async throws {
        let gate = AsyncGate(), polls = Counter()
        let srv = try LocalHTTP(loft: { _ in gate.blockRequest(); return loftJSON([goalJSON("g", "track")]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-\(polls.next())"))]}"#)
        }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])), every: .milliseconds(20))
        let follow = Task { await store.follow() }
        try await gate.waitEntered()
        for _ in 0..<500 where store.asked.first.map({ $0.q.id == "q-1" }) ?? true { try await Task.sleep(for: .milliseconds(10)) }
        #expect(!store.asked.isEmpty && store.asked.first?.q.id != "q-1", "questions stopped while the board was being read")
        #expect(store.goals.isEmpty)
        gate.open()
        for _ in 0..<500 where store.goals.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        #expect(store.goals.map(\.id) == ["g"])
        follow.cancel()
        for _ in 0..<5 { gate.open() }  // the next poll may be waiting
        await follow.value
    }

    @Test @MainActor func oneSilentHostKeepsNoGoalsBack() async throws {
        let gate = AsyncGate()
        let fast = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "track")]) }) { _ in .json(200, #"{"questions":[]}"#) }
        let slow = try LocalHTTP(loft: { _ in gate.blockRequest(); return loftJSON([]) }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { fast.stop(); slow.stop() }
        let store = testStore(StubVault(.success([fast, slow].map { Host(url: $0.url, name: "h", token: "t", device: "d") })))
        #expect(store.loadingGoals)
        let t = Task { await store.refresh() }
        try await gate.waitEntered()
        for _ in 0..<500 where store.goals.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        #expect(store.goals.map(\.id) == ["g"] && !store.loadingGoals)
        gate.open()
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
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])))
        let first = Task { await store.refresh() }
        try await gate.waitEntered()
        await store.refresh()
        gate.open()
        await first.value
        #expect(store.goals.map(\.id) == ["g2"], "an older reply came last")

        let third = Task { await store.refresh() }
        try await gate.waitEntered()
        await store.answer(try #require(store.asked.first), "Retry it")  // the host answers 401: it was revoked
        #expect(store.hosts[0].trouble == .unpaired && store.goals.isEmpty)
        gate.open()
        await third.value
        #expect(store.goals.isEmpty, "a revoked host's goals came back")
    }

    @Test @MainActor func aGoalHasTheQuestionsAndWorkspacesOfEveryHost() async throws {
        @Sendable func part(_ id: String, _ kind: String) -> String { #"{"id":"\#(id)","title":"T","kind":"\#(kind)","say":"S"}"# }
        let one = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "track", asks: ["q-1"], parts: [part("a", "track"), part("b", "done")]), goalJSON("other", "track")]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        let two = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "off", parts: [part("a", "off")])]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-1"))]}"#)  // the same id, about something else
        }
        defer { one.stop(); two.stop() }
        let store = testStore(StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })))
        await store.refresh()
        #expect(store.parts("g").map(\.id) == ["a", "b"] && store.parts("g").map(\.kind) == [.off, .done])
        #expect(store.asked(about: "g").map(\.id) == [one.url.absoluteString + "#q-1"])
        #expect(store.parts("other").isEmpty && store.asked(about: "other").isEmpty)  // an older host sends no parts
    }

    /// The two hosts' Lofts, as one store has them.
    @MainActor private func store(_ a: LocalHTTP.Resp, _ b: LocalHTTP.Resp) async throws -> Store {
        let one = try LocalHTTP(loft: { _ in a }) { _ in .json(200, #"{"questions":[]}"#) }, two = try LocalHTTP(loft: { _ in b }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { one.stop(); two.stop() }
        let store = testStore(StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })))
        await store.refresh()
        return store
    }

    @Test @MainActor func theCopyThatStandsForAGoalOnTwoHosts() async throws {
        func stands(_ a: (String, Bool), _ b: (String, Bool)) async throws -> [Goal.Kind] {
            func page(_ x: (String, Bool)) -> LocalHTTP.Resp { loftJSON([goalJSON("g", x.0, parts: [partJSON("p", x.0, workspace: "w", driven: x.1)], driven: x.1 ? 1 : 0)]) }
            let s = try await store(page(a), page(b))
            #expect(s.goals.count == 1 && s.goals[0].driven == (a.1 || b.1 ? 1 : 0))
            return s.goals.map(\.kind) + s.parts("g").map(\.kind)
        }
        let chiefs = ("track", true)
        for other in ["off", "quiet"] {  // it's Chief's to go on with
            #expect(try await stands(chiefs, (other, false)) == [.track, .track])
            #expect(try await stands((other, false), chiefs) == [.track, .track])
        }
        #expect(try await stands(chiefs, ("needs", false)) == [.needs, .needs], "a copy that needs you always shows")
        #expect(try await stands(("quiet", false), ("off", false)) == [.off, .off])
    }

    @Test @MainActor func progressCountsThePartsOfEveryHost() async throws {
        func part(_ id: String, _ kind: String = "track") -> String { partJSON(id, kind, workspace: id) }
        let alone = loftJSON([goalJSON("g", "track", parts: [part("a")], progress: (3, 9, "steps"))])
        let stacked = loftJSON([goalJSON("g", "track", parts: [part("a"), part("b", "done")], progress: (1, 2, "parts"))])
        #expect(try await store(alone, stacked).goals.map(\.detail) == ["S. 1 of 2 parts done"])
        #expect(try await store(stacked, alone).goals.map(\.detail) == ["S. 1 of 2 parts done"])
        #expect(try await store(alone, alone).goals.map(\.detail) == ["S. 3 of 9 steps done"])
        #expect(try await store(stacked, loftJSON([goalJSON("g", "track", parts: [part("c")], progress: (0, 9, "steps"))])).goals.map(\.detail) == ["S. 1 of 3 parts done"])
        let asks = loftJSON([goalJSON("g", "needs", parts: [part("b", "needs"), part("a")], progress: (1, 2, "parts"))])
        #expect(try await store(asks, loftJSON([])).goals.map(\.detail) == ["S. 1 of 2 parts done"], "b merged, and still has a question open")
    }

    @Test @MainActor func aGoalWithPartsOnTwoHostsIsOneAndAsUrgentAsItsPage() async throws {
        func part(_ id: String, _ kind: String, _ driven: Bool = false) -> String { partJSON(id, kind, workspace: id, driven: driven) }
        // a stack with one PR on each host: Chief's goes on, the other's agent stopped
        for swap in [false, true] {
            let a = loftJSON([goalJSON("#9", "track", parts: [part("#1", "track", true)], driven: 1)]), b = loftJSON([goalJSON("#9", "off", parts: [part("#2", "off")])])
            let s = try await swap ? store(b, a) : store(a, b)
            #expect(s.goals.map(\.kind) == [.off] && s.parts("#9").map(\.kind) == [.off, .track] && Loft.title(s) == "One goal off track")
        }
        // each host saw the part it drove merge, and still has the other's as open
        func half(_ mine: String, _ other: String) -> LocalHTTP.Resp { loftJSON([goalJSON("#9", "quiet", parts: [part(other, "quiet"), part(mine, "done", true)])]) }
        #expect(try await store(half("#1", "#2"), half("#2", "#1")).goals.isEmpty, "all of it is done")
        // one host has the stack, and the other has two of its PRs apart
        let s = try await store(loftJSON([goalJSON("#9", "track", asks: ["q-1"], parts: [part("#1", "track"), part("#2", "done"), part("#4", "track")], progress: (1, 3, "parts"))]),
                                loftJSON([goalJSON("#1", "off", parts: [part("#1", "off")]), goalJSON("#3", "quiet", parts: [part("#3", "quiet")]), goalJSON("#2", "quiet", parts: [part("#2", "quiet")])]))
        #expect(s.goals.map(\.id) == ["#9", "#3"] && s.goals.map(\.title) == ["#9", "#3"])
        #expect(s.goals[0].kind == .off && s.goals[0].progress == .init(done: 1, of: 3, unit: "parts"))
        #expect(s.goal("#1", had: [])?.id == "#9" && s.parts("#1") == s.parts("#9"), "a page opened before the first host answered")
        #expect(s.places("#9").count == 5)
        // #9, #1 and #2 are one stack, and neither host has all of it
        let top = loftJSON([goalJSON("#9", "track", parts: [part("#9", "track"), part("#1", "track")])]), end = loftJSON([goalJSON("#1", "track", parts: [part("#1", "track"), part("#2", "track")])])
        for swap in [false, true] {
            let s = try await swap ? store(end, top) : store(top, end)
            #expect(s.goals.map(\.title) == ["#9"] && s.parts("#9").count == 3)
        }
    }

    @Test @MainActor func whatShippedShowsOnceAndDecisionsOfBothHostsByTime() async throws {
        func shipped(_ id: String, _ at: Int) -> String { #"{"id":"\#(id)","title":"\#(id)","at":\#(at)}"# }
        func decided(_ what: String, _ at: Int) -> String { #"{"what":"\#(what)","why":"","goal":"g","workspace":"w","at":\#(at)}"# }
        let s = try await store(loftJSON([], shipped: [shipped("a", 30), shipped("b", 10)].joined(separator: ","), decided: [decided("x", 9), decided("z", 1)].joined(separator: ",")),
                                loftJSON([], shipped: [shipped("c", 20), shipped("a", 5)].joined(separator: ","), decided: [decided("y", 5), decided("x", 9)].joined(separator: ",")))
        #expect(s.shipped.map(\.id) == ["a", "c", "b"] && s.shipped.first?.at == 30)
        #expect(s.decided.map(\.what.what) == ["x", "y", "z"])
    }

    @Test @MainActor func anOpenGoalIsFoundAgainWhenItsPROpens() async throws {
        let s = try await store(loftJSON([goalJSON("shop #12", "track", parts: [partJSON("shop #12", "track", workspace: "w")]), goalJSON("other", "track", parts: [partJSON("o", "track", workspace: "v")])]),
                                loftJSON([goalJSON("theirs", "track", parts: [partJSON("t", "track", workspace: "w")])]))
        let host = s.hosts[0].id, had: Set = [Place(host: host, id: "w")]
        #expect(s.places("shop #12") == had)
        #expect(s.goal("shop sign-in", had: had)?.id == "shop #12", "the other host's w is another workspace")
        #expect(s.goal("other", had: had)?.id == "other", "its own id comes first")
        #expect(s.goal("shop sign-in", had: []) == nil && s.goal("shop sign-in", had: [Place(host: host, id: "gone")]) == nil)
    }

    @Test @MainActor func aQuestionNamesTheGoalItIsShownUnder() async throws {
        let one = try LocalHTTP(loft: { _ in loftJSON([goalJSON("#9", "quiet", parts: [partJSON("#1", "quiet", workspace: "w"), partJSON("#2", "quiet", workspace: "v")])]) }) { _ in .json(200, #"{"questions":[]}"#) }
        let two = try LocalHTTP(loft: { _ in loftJSON([goalJSON("#2", "needs", asks: ["q-1"], parts: [partJSON("#2", "needs", workspace: "w")])]) }) { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        defer { one.stop(); two.stop() }
        let store = testStore(StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })))
        await store.refresh()
        #expect(store.asked.map(store.headline).sorted() == ["Holds up #9", "Holds up fix"], "q-2 is about no goal, so it says its workspace")
    }

    @Test @MainActor func noGoalsIsSaidOnlyWhenEveryHostSaidSo() async throws {
        #expect(try await store(loftJSON([]), loftJSON([])).knowsGoals)
        #expect(try await !store(loftJSON([]), .json(500, "{}")).knowsGoals)
        #expect(try await !store(loftJSON([]), .json(401, "{}")).knowsGoals)
    }

    @Test @MainActor func aGoalsWorkspaceOpensOnTheHostItCameFrom() async throws {
        @Sendable func part(_ id: String, _ kind: String, _ more: String = #","workspace":"w""#) -> String { #"{"id":"\#(id)","title":"T","kind":"\#(kind)","say":"S"\#(more)}"# }
        let one = try LocalHTTP(loft: { _ in loftJSON([goalJSON("other", "track", parts: [part("b", "track")]), goalJSON("g", "track", parts: [part("a", "track"), part("old", "done", "")])]) }) { _ in .json(200, #"{"questions":[]}"#) }
        let two = try LocalHTTP(loft: { _ in loftJSON([goalJSON("g", "off", parts: [part("a", "off")])]) }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { one.stop(); two.stop() }
        let store = testStore(StubVault(.success([one, two].map { Host(url: $0.url, name: "h", token: "t", device: "d") })))
        await store.refresh()
        let parts = store.parts("g")
        #expect(parts.map(\.id) == ["a", "old"])
        #expect(store.place(parts[0], of: "g") == Place(host: two.url, id: "w"), "both hosts call it w, and so does the other goal")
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

    /// The host types an id once: the same words sent again must keep it, whatever its agent shows by then (they may be what changed it),
    /// and other words must not.
    @Test func aMessageIsTheSameOnlyWhenItSaysTheSame() {
        let m = Message(seen: "f", key: nil, text: "go")
        #expect(m.same(Message(seen: "f", key: nil, text: "go")))
        #expect(m.same(Message(seen: nil, key: nil, text: "go")), "the first try may have answered the question")
        for other in [Message(seen: "f", key: "1", text: nil), Message(seen: "f", key: nil, text: "stop")] { #expect(!m.same(other)) }
        let pick = Message(seen: "f", key: "1", text: nil)
        #expect(pick.same(Message(seen: "f", key: "1", text: nil)) && !pick.same(Message(seen: "g", key: "1", text: nil)), "1 is another choice on another question")
        #expect(!pick.same(Message(seen: "f", key: "2", text: nil)) && !pick.same(m))
    }

    private func lostLine(_ text: String, about: String = "") -> ChatLine {
        ChatLine(id: "phone:m-1", kind: about.isEmpty ? "you" : "answer", text: text, at: 1, about: about, lost: "unsure", decided: nil)
    }

    @Test func aMessageWithNoWordBackKeepsItsIdUntilYouAskAnew() {
        let sent = Saying(id: "m-1", text: "Hi")
        #expect(Saying.next("Hi", after: sent).id == "m-1")
        #expect(Saying.next("Hello", after: sent).id != "m-1" && Saying.next("Hi", after: nil).id != "m-1")
        #expect(Saying.next("Hi", after: sent, lost: "phone:m-1").id != "m-1", "the host lists that very one as lost, and would take its id for sent")
        #expect(Saying.next("Hi", after: sent, lost: "phone:m-0").id == "m-1", "Send again was itself sent, with no word back")
    }

    @Test func sendingAnAnswerAgainNamesItsQuestionAsFarAsItFits() {
        #expect(Saying.again(lostLine("Hi")) == "Hi")
        #expect(Saying.again(lostLine("Lint only", about: "Run it?")) == "My answer to “Run it?”: Lint only")
        let long = Saying.again(lostLine(String(repeating: "a", count: 3900), about: String(repeating: "é👍🏽", count: 200)))
        #expect(long.unicodeScalars.count <= 4000 && long.contains("…”: aaa"))
        #expect(Saying.again(lostLine(String(repeating: "a", count: 4000), about: "Run it?")).count == 4000)
    }

    @Test func aDecisionWithNoWordBackKeepsItsId() {
        let sent = Decision(asked: "a", ids: ["1", "2"], allow: true)
        #expect(Decision(asked: "a", ids: ["1", "2"], allow: true).after(sent).id == sent.id)
        for other in [Decision(asked: "b", ids: ["1", "2"], allow: true), Decision(asked: "a", ids: ["1"], allow: true), Decision(asked: "a", ids: ["1", "2"], allow: false)] {
            #expect(other.after(sent).id == other.id)
        }
        #expect(sent.after(nil).id == sent.id)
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
        let store = testStore(StubVault(.success(hosts)))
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
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "s", token: "t", device: "d")])))
        let slow = Task { await store.refresh() }
        try await gate.waitEntered()
        await store.refresh()
        gate.open()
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
        #expect([0, 11, 13, 72, 167].map { day(noon - $0 * 3600, now: Date(timeIntervalSince1970: noon), in: utc) } == ["Today", "Today", "Yesterday", "Sunday", "A week ago"])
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

    @Test func asyncGateTimesOutCleanlyWhenNoRequestArrives() async {
        let gate = AsyncGate()
        do {
            try await gate.waitEntered(timeout: .milliseconds(50))
            Issue.record("waitEntered should time out cleanly")
        } catch is GateTimeout {
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        // A timed-out blockRequest removes itself synchronously so a subsequent open() still releases the next waiter
        let gate2 = AsyncGate()
        await Task.detached { gate2.blockRequest(timeout: .milliseconds(40)) }.value
        #expect(gate2.timedOut)
        gate2.open()
        await Task.detached { gate2.blockRequest(timeout: .milliseconds(500)) }.value
    }

    @Test @MainActor func theKeychainKeepsReplacesProtectsAndResetsCorruptItems() async throws {
        let account = "test-" + UUID().uuidString
        let vault = Vault(account: account)
        defer { _ = vault.clear() }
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

        let srv = try LocalHTTP { req in
            if req.path == "/v1/pair" { return .json(200, #"{"token":"tok-ok","name":"studio","device":"d"}"#) }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let store = testStore(vault)
        #expect(store.vaultError == .corrupt)
        let link = try #require(PairLink(url: srv.url, code: "ABCDE-FGHJK"))
        do {
            try await store.pair(link, phone: "iPhone")
            Issue.record("pair should have refused to overwrite a corrupt vault")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        var out: CFTypeRef?
        #expect(SecItemCopyMatching(query.merging([kSecReturnData: true]) { $1 } as CFDictionary, &out) == errSecSuccess)
        #expect((out as? Data) == rawCorrupt)

        // Explicit reset deletes the corrupt item and allows pairing again
        let before = store.shown
        store.toggleProject("acme/a")
        #expect(store.resetVault() && !store.isProjectFiltered && store.known.selectedProjects.isEmpty)
        #expect(store.count == 0 && store.shown != before, "or the old pairings' notifications, reminders, badge and widget would stay")
        #expect(store.vaultError == nil && vault.load() == .success([]))
        try await store.pair(link, phone: "iPhone")
        #expect(store.hosts.map(\.host.token) == ["tok-ok"])

        // Failed clear leaves vaultError intact
        let badClear = StubVault(.failure(.corrupt))
        badClear.clearAllowed = false
        let stuckStore = testStore(badClear)
        #expect(!stuckStore.resetVault() && stuckStore.vaultError == .corrupt && badClear.clearCalls == 1)

        // resetVault() must refuse to wipe healthy or temporarily unavailable vaults without calling clear()
        let healthyVault = StubVault(.success([a]))
        let healthyStore = testStore(healthyVault)
        #expect(!healthyStore.resetVault() && healthyVault.clearCalls == 0 && healthyStore.hosts.map(\.host) == [a] && healthyStore.vaultError == nil)

        let unavailVault = StubVault(.failure(.unavailable))
        let unavailStore = testStore(unavailVault)
        #expect(!unavailStore.resetVault() && unavailVault.clearCalls == 0 && unavailStore.vaultError == .unavailable)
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

    @Test @MainActor func storeDeduplicatesRepeatedQuestionIDsWithoutCrashing() async throws {
        let srv = try LocalHTTP { _ in
            .json(200, #"{"questions":[\#(questionJSON(id: "dup-1", seen: "v1", text: "First")),\#(questionJSON(id: "dup-1", seen: "v2", text: "Duplicate"))]}"#)
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "tok1", device: "d")
        let store = testStore(StubVault(.success([host])))
        await store.refresh()
        #expect(store.asked.count == 1 && store.asked.first?.q.question == "First")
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
        defer { gate1.openAll(); srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "tok1", device: "d")
        let store = testStore(StubVault(.success([host])))

        // Start slow GET #1, then complete fast GET #2 before releasing GET #1
        let t1 = Task { await store.refresh() }
        try await gate1.waitEntered()
        await store.refresh()
        #expect(store.asked.map(\.q.id) == ["q-new"])
        gate1.open()
        await t1.value
        #expect(!gate1.timedOut)
        #expect(store.asked.map(\.q.id) == ["q-new"], "older GET finishing last must not overwrite newer questions")

        // 401 on answer() must immediately mark host unpaired and clear questions without waiting for poll
        let a = try #require(store.asked.first)
        let settled = await store.answer(a, "Retry it")
        #expect(!settled)
        #expect(store.hosts.first?.trouble == .unpaired)
        #expect(store.asked.isEmpty)
    }

    /// A connection from before the phone moved networks is found dead on its next use. An answer is never sent twice for it.
    @Test func aReadWhoseConnectionWasLostIsTriedAgain() async throws {
        let first = First()
        let srv = try LocalHTTP { req in
            if req.method == "POST" || first.age() < 0.3 { return .init(status: 0, headers: [], body: Data()) }
            return .json(200, #"{"questions":[\#(questionJSON())]}"#)
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d")
        let got = try await API.questions(host, etag: nil)
        #expect(got?.questions.map(\.id) == ["q-1"])
        await #expect(throws: Trouble.unreachable) { try await API.answer(host, try #require(got?.questions.first), "Retry it") }
        #expect(srv.requests.filter { $0.method == "GET" }.count > 1 && srv.requests.filter { $0.method == "POST" }.count == 1)
    }

    /// A notification waits for the host that sent it, and only briefly for the others.
    @Test func theHostThatMattersGetsLongerThanTheRest() async throws {
        let slow: @Sendable (LocalHTTP.Req) -> LocalHTTP.Resp = { _ in Thread.sleep(forTimeInterval: 4.5); return .json(200, #"{"questions":[]}"#) }
        let one = try LocalHTTP(slow), two = try LocalHTTP(slow)
        defer { one.stop(); two.stop() }
        let lists = await API.questions([Host(url: one.url, name: "a", token: "t", device: "a"), Host(url: two.url, name: "b", token: "t", device: "b")], first: "a")
        #expect(lists.first { $0.host.device == "a" }?.questions != nil)
        #expect(lists.contains { $0.host.device == "b" && $0.questions == nil })
    }

    @Test @MainActor func aHostThatTakesLongHoldsUpNoOther() async throws {
        let gate = AsyncGate(), quick = Counter()
        let slow = try LocalHTTP { _ in gate.blockRequest(); return .json(200, #"{"questions":[]}"#) }
        let fast = try LocalHTTP { _ in .json(200, #"{"questions":[\#(questionJSON(id: "q-\(quick.next())"))]}"#) }
        defer { slow.stop(); fast.stop() }
        let store = testStore(StubVault(.success([Host(url: slow.url, name: "slow", token: "t", device: "s"), Host(url: fast.url, name: "fast", token: "t", device: "f")])), every: .milliseconds(50))
        let following = Task { await store.follow() }
        try await gate.waitEntered()
        for _ in 0..<100 where fast.requests.filter({ $0.path == "/v1/questions" }).count < 4 { try await Task.sleep(for: .milliseconds(50)) }
        #expect(fast.requests.filter { $0.path == "/v1/questions" }.count >= 4, "the fast host is asked again and again")
        #expect(slow.requests.filter { $0.path == "/v1/questions" }.count == 1, "the slow one once, until it answers")
        #expect(store.hosts.map(\.fresh) == [false, true])
        gate.open()
        following.cancel()
        await following.value
        #expect(store.hosts.allSatisfy { !$0.fresh }, "in the background nothing counts as current")
    }

    /// The one that went to the background ends while the next waits for the same host, which must not be asked a second time for it.
    @Test @MainActor func followingAgainAsksASlowHostOnce() async throws {
        let gate = AsyncGate()
        let slow = try LocalHTTP { if $0.path == "/v1/questions" { gate.blockRequest() }; return .json(200, #"{"questions":[]}"#) }
        defer { slow.stop() }
        let store = testStore(StubVault(.success([Host(url: slow.url, name: "slow", token: "t", device: "s")])), every: .milliseconds(50))
        let asked = { slow.requests.filter { $0.path == "/v1/questions" }.count }
        let before = Task { await store.follow() }
        try await gate.waitEntered()
        before.cancel()
        let after = Task { await store.follow() }
        try await gate.waitEntered()
        await before.value
        let now = asked()
        try await Task.sleep(for: .milliseconds(500))
        #expect(now == 2 && asked() == 2)
        after.cancel()
        for _ in 0..<asked() { gate.open() }
        await after.value
    }

    @Test @MainActor func comingBackReachesTheSameHostsAgain() async throws {
        let srv = try LocalHTTP { _ in .json(200, #"{"questions":[]}"#) }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])))
        #expect(store.reachable(active: true) == [])
        await store.refresh()
        #expect(store.reachable(active: true) == ["d"] && store.reachable(active: false) == [])
    }

    /// A push can name a question before its host's list does.
    @Test @MainActor func aQuestionOnItsWayIsNotSettled() async throws {
        let srv = try LocalHTTP { _ in .json(200, #"{"questions":[\#(questionJSON())]}"#) }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d"), store = testStore(StubVault(.success([host])))
        await store.refresh()
        store.doubt(host.id, unlessKnown: "q-1")
        #expect(store.hosts.first?.fresh == true)
        store.doubt(host.id, unlessKnown: "q-2")
        #expect(store.hosts.first?.fresh == false && store.loading)
    }

    @Test @MainActor func theChiefTabShowsThePickedHostElseTheFirst() {
        let a = Host(url: URL(string: "https://a.ts.net")!, name: "a", token: "t", device: "a"), b = Host(url: URL(string: "https://b.ts.net")!, name: "b", token: "t", device: "b")
        let store = testStore(StubVault(.success([a, b])))
        #expect(store.chiefHost("https://b.ts.net")?.host == b && store.chiefHost(nil)?.host == a && store.chiefHost("https://gone.ts.net")?.host == a)
        @AppStorage(Chief.chosenKey) var picked = ""
        defer { picked = "" }
        (picked, store.floor) = ("https://b.ts.net", .loft)
        #expect(Push().shown(store) == nil)
        store.floor = .chief
        #expect(Push().shown(store) == "b")
        picked = "https://a.ts.net"
        #expect(Push().shown(store) == "a")
        store.lookAtChief(b.url)  // its alert was tapped, and the tab hasn't been drawn yet
        #expect(store.chiefHost("https://a.ts.net")?.host == b && Push().shown(store) == "b")
    }

    /// The badge counts what's open. With the sender out of reach, what it said last time was before this question.
    @Test @MainActor func aPushFromAHostOutOfReachLeavesTheBadge() async throws {
        let srv = try LocalHTTP { _ in .json(200, #"{"questions":[]}"#) }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "badge-" + UUID().uuidString)
        let push = { let c = UNMutableNotificationContent(); c.userInfo = ["host": host.device, "question": "q-1"]; return c }
        let reached = push(), not = push()
        await Alerts.fill(reached, hosts: [host])
        #expect(reached.badge == 0)
        let other = push(), gone = Host(url: URL(string: "http://127.0.0.1:1")!, name: "gone", token: "t", device: "gone")
        await Alerts.fill(other, hosts: [host, gone])
        #expect(other.badge == nil && other.title == "Already settled", "a count that leaves a host out is no count")
        srv.stop()
        await Alerts.fill(not, hosts: [host])
        #expect(not.badge == nil)
    }

    @Test @MainActor func storeChangedRecoversOnNewVersionConfirmedVersionAndDisappearance() async throws {
        // Case A: .changed -> failed refresh (503) -> later refresh returns v2 (note updates to "This is what it asks now.")
        let phaseA = Counter()
        let srvA = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            switch phaseA.next() {
            case 1: return .json(200, #"{"questions":[\#(questionJSON(id: "q-1", seen: "v1", text: "Old"))]}"#)
            case 2: return .json(503, #"{"error":"down"}"#)
            default: return .json(200, #"{"questions":[\#(questionJSON(id: "q-1", seen: "v2", text: "Updated"))]}"#)
            }
        }
        defer { srvA.stop() }
        let storeA = testStore(StubVault(.success([Host(url: srvA.url, name: "studio", token: "t1", device: "d")])))
        await storeA.refresh()
        let a1 = try #require(storeA.asked.first)
        #expect(await storeA.answer(a1, "Retry it") == false)
        #expect(storeA.isStale(a1))
        #expect(storeA.notes[a1.id]?.contains("Couldn't load") == true)
        #expect(await storeA.answer(a1, "Retry it") == false)
        await storeA.refresh()
        let a1Updated = try #require(storeA.asked.first)
        #expect(a1Updated.q.seen == "v2" && !storeA.isStale(a1Updated))
        #expect(storeA.notes[a1Updated.id]?.contains("This is what it asks now.") == true)

        // Case B: .changed -> 503 -> later refresh confirms v1 unchanged (stale + note cleared so user can retry)
        let phaseB = Counter()
        let srvB = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            switch phaseB.next() {
            case 1: return .json(200, #"{"questions":[\#(questionJSON(id: "q-b", seen: "v1"))]}"#)
            case 2: return .json(503, #"{"error":"down"}"#)
            default: return .json(200, #"{"questions":[\#(questionJSON(id: "q-b", seen: "v1"))]}"#)
            }
        }
        defer { srvB.stop() }
        let storeB = testStore(StubVault(.success([Host(url: srvB.url, name: "sB", token: "tB", device: "d")])))
        await storeB.refresh()
        let ab = try #require(storeB.asked.first)
        #expect(await storeB.answer(ab, "Retry it") == false)
        #expect(storeB.isStale(ab))
        await storeB.refresh()
        let abConfirmed = try #require(storeB.asked.first)
        #expect(!storeB.isStale(abConfirmed) && storeB.notes[abConfirmed.id] == nil)

        // Case C: .changed -> follow-up refresh returns empty list (treated as settled with no orphaned note)
        let phaseC = Counter()
        let srvC = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            return phaseC.next() == 1 ? .json(200, #"{"questions":[\#(questionJSON(id: "q-c", seen: "v1"))]}"#) : .json(200, #"{"questions":[]}"#)
        }
        defer { srvC.stop() }
        let storeC = testStore(StubVault(.success([Host(url: srvC.url, name: "sC", token: "tC", device: "d")])))
        await storeC.refresh()
        let ac = try #require(storeC.asked.first)
        #expect(await storeC.answer(ac, "Retry it") == true)
        #expect(storeC.notes.isEmpty && storeC.staleSeen.isEmpty)
        #expect(storeC.done?.words == "That was already settled.")

        // Case D: .changed -> immediate follow-up refresh returns same v1 (200) or 304 (must leave feedback and allow retry)
        for status in [200, 304] {
            let phaseD = Counter()
            let srvD = try LocalHTTP { req in
                if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
                if phaseD.next() == 1 {
                    return .json(200, #"{"questions":[\#(questionJSON(id: "q-d", seen: "v1"))]}"#, headers: [("ETag", "\"e1\"")])
                }
                return status == 304
                    ? LocalHTTP.Resp(status: 304, headers: [], body: Data())
                    : .json(200, #"{"questions":[\#(questionJSON(id: "q-d", seen: "v1"))]}"#)
            }
            defer { srvD.stop() }
            let storeD = testStore(StubVault(.success([Host(url: srvD.url, name: "sD", token: "tD", device: "d")])))
            await storeD.refresh()
            let ad = try #require(storeD.asked.first)
            #expect(await storeD.answer(ad, "Retry it") == false)
            #expect(!storeD.isStale(ad))
            #expect(storeD.notes[ad.id]?.contains("Try again") == true)
        }
    }

    /// The first refresh after .changed fails, and the next one that works no longer lists the question.
    @Test @MainActor func storeChangedThenDownThenGoneLeavesNothingBehind() async throws {
        let phase = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(409, #"{"did":"changed"}"#) }
            switch phase.next() {
            case 1: return .json(200, #"{"questions":[\#(questionJSON(id: "q-1", seen: "v1"))]}"#)
            case 2: return .json(503, #"{"error":"down"}"#)
            default: return .json(200, #"{"questions":[]}"#)
            }
        }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t1", device: "d")])))
        await store.refresh()
        let a = try #require(store.asked.first)
        #expect(await store.answer(a, "Retry it") == false)
        #expect(store.isStale(a) && store.notes[a.id] != nil)
        await store.refresh()
        #expect(store.asked.isEmpty && store.notes.isEmpty && store.staleSeen.isEmpty)
    }

    /// Push.act says "Your answer wasn't recorded" on false, so what the host did has to outlive its pairing here.
    @Test(arguments: [(200, "tick", true), (409, "stale", true), (409, "changed", false), (409, "held", false)])
    @MainActor func anAnswerKeepsItsOutcomeWhenItsHostIsUnpairedMeanwhile(code: Int, did: String, settled: Bool) async throws {
        let gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") {
                gate.blockRequest()
                return .json(code, #"{"did":"\#(did)"}"#)
            }
            if req.method == "DELETE" { return .json(200, #"{"ok":true}"#) }
            return .json(200, #"{"questions":[\#(questionJSON())]}"#)
        }
        defer { gate.openAll(); srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "t1", device: "d")
        let store = testStore(StubVault(.success([host])))
        await store.refresh()
        let a = try #require(store.asked.first)
        let sent = Task { await store.answer(a, "Retry it") }
        try await gate.waitEntered()
        await store.unpair(host)
        gate.open()
        #expect(await sent.value == settled)
        #expect(!gate.timedOut && store.hosts.isEmpty && store.notes.isEmpty && store.sending.isEmpty)
    }

    @Test @MainActor func anAnswerWaitsForItsHostAndGoesOnlyToTheSameQuestion() async throws {
        let sent = Counter(), asked = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return sent.next() == 2 ? .json(200, #"{"did":"tick"}"#) : .json(503, "{}") }
            let n = asked.next()
            return .json(200, #"{"questions":[\#(n < 3 ? questionJSON(id: "q-1", seen: "v1") : questionJSON(id: "q-2", seen: "v\(n)"))]}"#)
        }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t", device: "d")])))
        await store.refresh()
        #expect(await store.answer(try #require(store.asked.first), "Retry it"))
        #expect(store.held.map(\.answer) == ["Retry it"] && store.asked.isEmpty)
        await store.refresh()  // the host is back, asking the same
        #expect(store.held.isEmpty && store.asked.isEmpty)
        #expect(store.done?.words == "Answered: Retry it")

        await store.refresh()
        let second = try #require(store.asked.first)
        #expect(await store.answer(second, "Retry it"))
        await store.refresh()  // it asks something else now
        #expect(store.held.isEmpty && store.asked.map(\.id) == [second.id])
        #expect(store.notes[second.id]?.contains("changed before") == true)
        #expect(srv.requests.filter { $0.path.hasSuffix("/answer") }.count == 3)
    }

    /// A paired host with one question, and what this phone stored of it.
    @MainActor private func heard(_ srv: LocalHTTP) async -> (Store, Host) {
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d"), store = testStore(StubVault(.success([host])))
        await store.refresh()
        return (store, host)
    }

    @Test @MainActor func severalAnswersSettledElsewhereAreAllNamed() async throws {
        let asked = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(503, "{}") }
            return .json(200, asked.next() == 1 ? #"{"questions":[\#(questionJSON(id: "q-1", text: "Run it?")),\#(questionJSON(id: "q-2", text: "Keep it?"))]}"# : #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let (store, host) = await heard(srv)
        for a in store.asked { #expect(await store.answer(a, "Retry it")) }
        #expect(store.held.count == 2)

        store.watched = { false }  // a push started the app: nobody could read why they were dropped
        await store.refresh()
        #expect(store.held.count == 2 && store.done == nil)
        #expect(Store(vault: StubVault(.success([host])), known: store.known).held.count == 2)

        store.watched = { true }
        await store.refresh()
        #expect(store.held.isEmpty && store.known.held.isEmpty)
        #expect(store.done?.words.contains("Run it?") == true && store.done?.words.contains("Keep it?") == true)
        #expect(srv.requests.filter { $0.path.hasSuffix("/answer") }.count == 2)
    }

    @Test @MainActor func aQuestionThatChangedUnseenIsOpenAgain() async throws {
        let asked = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(503, "{}") }
            return .json(200, #"{"questions":[\#(questionJSON(seen: asked.next() == 1 ? "v1" : "v2"))]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        await store.answer(try #require(store.asked.first), "Retry it")
        #expect(store.asked.isEmpty)
        store.watched = { false }
        await store.refresh()
        #expect(store.asked.map(\.q.seen) == ["v2"], "it needs an answer, so the badge counts it")
        #expect(store.held.count == 1)
    }

    /// Revoked while a board and an answer are on their way, or unpaired: nothing of the host is left, and nothing late brings it back.
    @Test @MainActor func aHostThatIsGoneLeavesNothingBehind() async throws {
        let board = AsyncGate(), sent = AsyncGate(), boards = Counter(), lists = Counter()
        let all: @Sendable (LocalHTTP.Req) -> LocalHTTP.Resp = { req in
            switch req.path {
            case "/v1/questions": return lists.next() == 1 ? .json(200, #"{"questions":[\#(questionJSON())]}"#) : .json(401, "{}")
            case "/v1/center":
                if boards.next() == 2 { board.blockRequest() }
                return .json(200, #"{"workspaces":[]}"#)
            case "/v1/loft": return .json(200, #"{"goals":[],"shipped":[],"decided":[],"confidence":"low"}"#)
            default:
                sent.blockRequest()
                return .json(503, "{}")
            }
        }
        let srv = try LocalHTTP(loft: all, board: true, all)
        defer { srv.stop() }
        let (store, host) = await heard(srv), known = store.known
        func stored() -> [Bool] { [known.last([Question].self, "questions", host) != nil, known.last(LoftPage.self, "loft", host) != nil, known.last(BoardPage.self, "board", host) != nil] }
        #expect(stored() == [true, true, true])

        let first = try #require(store.asked.first), answer = Task { await store.answer(first, "Retry it") }
        try await sent.waitEntered()
        let refresh = Task { await store.refresh() }
        try await board.waitEntered()
        while store.hosts[0].trouble != .unpaired { try await Task.sleep(for: .milliseconds(10)) }
        board.open()
        sent.open()
        await refresh.value
        #expect(await answer.value == false)
        store.keep(["late"], "chief", host)  // a screen's own page
        #expect(stored() == [false, false, false] && known.last([String].self, "chief", host) == nil)
        #expect(store.held.isEmpty && known.held.isEmpty && store.hosts[0].boardPage.page == nil)
    }

    @Test @MainActor func unpairingForgetsPagesAndAnswers() async throws {
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(503, "{}") }
            return req.method == "DELETE" ? .json(200, #"{"ok":true}"#) : .json(200, #"{"questions":[\#(questionJSON())]}"#)
        }
        defer { srv.stop() }
        let (store, host) = await heard(srv)
        await store.answer(try #require(store.asked.first), "Retry it")
        #expect(store.known.held.count == 1)
        await store.unpair(host)
        #expect(store.hosts.isEmpty && store.hostNotices.isEmpty)
        #expect(store.known.last([Question].self, "questions", host) == nil && store.known.held.isEmpty)
    }

    /// What's shown is as old as its oldest page, and an answer makes the other questions no newer.
    @Test @MainActor func agesAreThoseOfThePagesShown() async throws {
        let up = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(200, #"{"did":"tick"}"#) }
            return up.next() == 1 ? .json(503, "{}") : .json(200, #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d"), known = Known(name: "test-" + UUID().uuidString), hours = { (n: Double) in Date.now - n * 3600 }
        defer { try? FileManager.default.removeItem(at: known.root) }
        known.keep(try JSONDecoder().decode([Question].self, from: Data("[\(questionJSON(id: "q-1")),\(questionJSON(id: "q-2"))]".utf8)), "questions", host, at: hours(5))
        known.keep(LoftPage(goals: [], shipped: [], decided: [], confidence: "low"), "loft", host, at: hours(30))
        known.keep(BoardPage(workspaces: []), "board", host, at: hours(40))
        let store = Store(vault: StubVault(.success([host])), known: known, every: .seconds(600))
        func age(_ d: Date?, is hours: Double) -> Bool { abs((d.map { -$0.timeIntervalSinceNow } ?? 0) / 3600 - hours) < 0.1 }
        #expect(!store.unheard && store.loading)
        #expect(age(store.asOf, is: 30) && age(store.oldest([store.hosts[0].boardPage.updated]), is: 40))

        #expect(await store.answer(try #require(store.asked.first), "Retry it"))
        let after = try #require(known.last([Question].self, "questions", host))
        #expect(after.page.map(\.id) == ["q-2"] && age(after.at, is: 5))
        await store.refresh()
        #expect(store.offline && age(store.asOf, is: 30))
        await store.refresh()  // it has questions again, and still not its goals or its board
        #expect(!store.offline && !store.loading && store.hosts[0].trouble == nil)
        #expect(age(store.asOf, is: 30) && age(store.oldest([store.hosts[0].boardPage.updated]), is: 40))
        #expect(store.oldest([store.hosts[0].updated]) == nil)
    }

    @Test @MainActor func whatTwoHostsDroppedIsAllSaid() async throws {
        let handler: @Sendable (String) -> @Sendable (LocalHTTP.Req) -> LocalHTTP.Resp = { words in
            let asked = Counter()
            return { req in
                if req.path.hasSuffix("/answer") { return .json(503, "{}") }
                return .json(200, asked.next() == 1 ? #"{"questions":[\#(questionJSON(text: words))]}"# : #"{"questions":[]}"#)
            }
        }
        let one = try LocalHTTP(handler("Run it?")), two = try LocalHTTP(handler("Keep it?"))
        defer { one.stop(); two.stop() }
        let store = testStore(StubVault(.success([Host(url: one.url, name: "studio", token: "t", device: "d"), Host(url: two.url, name: "mini", token: "t", device: "e")])))
        await store.refresh()
        let last = try #require(store.asked.last), before = store.shown
        await store.answer(last, "Retry it")
        #expect(!store.loading && store.shown != before, "the badge has one less to count")
        let holding = store.shown
        store.takeBack(try #require(store.held.first))
        #expect(!store.loading && store.shown != holding && store.asked.count == 2)
        for a in store.asked { await store.answer(a, "Retry it") }
        await store.refresh()
        #expect(store.held.isEmpty)
        #expect(store.done?.words.contains("Run it?") == true && store.done?.words.contains("Keep it?") == true)
    }

    @Test @MainActor func whyOneWasDroppedOutlivesTheNextOnesSuccess() async throws {
        let asked = Counter(), sent = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return sent.next() > 2 ? .json(200, #"{"did":"tick"}"#) : .json(503, "{}") }
            return .json(200, #"{"questions":[\#(asked.next() == 1 ? questionJSON(id: "q-1", text: "Run it?") + "," : "")\#(questionJSON(id: "q-2", text: "Keep it?"))]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        for a in store.asked { await store.answer(a, "Retry it") }
        await store.refresh()
        #expect(store.held.isEmpty && store.asked.isEmpty)
        #expect(store.done?.words.contains("“Run it?” is settled") == true && store.done?.words.contains("Answered: Retry it") == true)
    }

    @Test @MainActor func whyOneWasDroppedOutlivesAnotherThatSettles() async throws {
        let asked = Counter(), sent = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return sent.next() > 2 ? .json(200, #"{"did":"changed"}"#) : .json(503, "{}") }
            let first = questionJSON(id: "q-1", text: "Run it?"), second = questionJSON(id: "q-2", text: "Keep it?")
            let open = switch asked.next() { case 1: [first, second]; case 2: [second]; default: [] as [String] }  // none by the time the second is answered
            return .json(200, #"{"questions":[\#(open.joined(separator: ","))]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        for a in store.asked { await store.answer(a, "Retry it") }
        await store.refresh()
        #expect(store.held.isEmpty && store.asked.isEmpty)
        #expect(store.done?.words.contains("“Run it?” is settled") == true && store.done?.words.contains("That was already settled.") == true)
    }

    @Test @MainActor func aHostLostAgainIsTriedOnce() async throws {
        let srv = try LocalHTTP { req in
            req.path.hasSuffix("/answer") ? .json(503, "{}") : .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        for a in store.asked { await store.answer(a, "Retry it") }
        await store.refresh()
        #expect(store.held.count == 2 && srv.requests.filter { $0.path.hasSuffix("/answer") }.count == 3)
    }

    /// Answered on a notification before the app had its question: a list from before that, still on its way, doesn't settle it.
    @Test @MainActor func aListOlderThanAHeldAnswerDoesntDropIt() async throws {
        let lists = Counter(), gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(503, "{}") }
            if lists.next() == 2 { gate.blockRequest() }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let (store, host) = await heard(srv)
        let refresh = Task { await store.refresh() }
        try await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON().utf8))
        #expect(await store.answer(Store.Asked(host: host, q: new), "Retry it"))
        #expect(store.loading, "what the app has of this host isn't current")
        gate.open()
        await refresh.value
        #expect(store.held.count == 1 && store.done == nil)
        await store.refresh()  // and one asked for after it does
        #expect(store.held.isEmpty && store.done?.words.contains("is settled") == true)
    }

    /// The same for a question whose words are newer on the notification than in the app.
    @Test @MainActor func anOlderVersionOfAQuestionDoesntDropItsAnswer() async throws {
        let lists = Counter(), sent = Counter(), gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return sent.next() == 1 ? .json(503, "{}") : .json(200, #"{"did":"tick"}"#) }
            let n = lists.next()
            if n == 2 { gate.blockRequest() }
            return .json(200, #"{"questions":[\#(questionJSON(seen: n < 3 ? "v1" : "v2"))]}"#)
        }
        defer { srv.stop() }
        let (store, host) = await heard(srv)
        let refresh = Task { await store.refresh() }
        try await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON(seen: "v2").utf8))
        #expect(await store.answer(Store.Asked(host: host, q: new), "Retry it"))
        #expect(store.loading)
        gate.open()
        await refresh.value
        #expect(store.held.count == 1 && store.notes.isEmpty)
        await store.refresh()
        #expect(store.held.isEmpty && store.done?.words == "Answered: Retry it")
    }

    /// With the app out of sight its list may be from an earlier push, so it says nothing about other questions.
    @Test @MainActor func anAnswerHeldOutOfSightDoubtsTheList() async throws {
        let srv = try LocalHTTP { req in req.path.hasSuffix("/answer") ? .json(503, "{}") : .json(200, #"{"questions":[\#(questionJSON())]}"#) }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        store.watched = { false }
        await store.answer(try #require(store.asked.first), "Retry it")
        #expect(store.held.count == 1 && store.loading)
    }

    /// Tried again out of sight, right after a new list came in: that list still counts, so the badge and the notifications can go by it.
    @Test @MainActor func aHeldAnswerTriedAgainOutOfSightKeepsTheNewList() async throws {
        let lists = Counter(), sent = Counter()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { _ = sent.next(); return .json(503, "{}") }
            let other = lists.next() == 1 ? "," + questionJSON(id: "q-2") : ""  // answered elsewhere by the second list
            return .json(200, #"{"questions":[\#(questionJSON(id: "q-1"))\#(other)]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        await store.answer(try #require(store.asked.first { $0.q.id == "q-1" }), "Retry it")
        #expect(store.held.count == 1 && store.asked.count == 1)
        store.watched = { false }
        await store.refresh()
        #expect(sent.next() == 3, "it was tried again")
        #expect(store.held.count == 1 && store.asked.isEmpty && !store.loading)
    }

    /// A list that's no longer wanted still says when the host has forgotten this phone.
    @Test @MainActor func aRevokedPhoneForgetsWhateverElseHappened() async throws {
        let lists = Counter(), gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(503, "{}") }
            guard lists.next() > 1 else { return .json(200, #"{"questions":[\#(questionJSON(id: "q-1"))]}"#) }
            gate.blockRequest()
            return .json(401, "{}")
        }
        defer { srv.stop() }
        let (store, host) = await heard(srv)
        #expect(store.known.last([Question].self, "questions", host) != nil)
        let refresh = Task { await store.refresh() }
        try await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON(id: "q-2").utf8))
        await store.answer(Store.Asked(host: host, q: new), "Retry it")
        #expect(store.held.count == 1)
        gate.open()
        await refresh.value
        #expect(store.hosts[0].trouble == .unpaired && store.held.isEmpty)
        #expect(store.known.last([Question].self, "questions", host) == nil)
    }

    /// Paired again while one held answer is on its way: the new pairing has no list yet, which says nothing about the next one.
    @Test @MainActor func pairingAgainWhileAnswersGoKeepsTheRest() async throws {
        let answers = Counter(), sent = AsyncGate(), listed = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path == "/v1/pair" { return .json(200, #"{"token":"new","name":"studio","device":"e"}"#) }
            if req.method == "DELETE" { return .json(200, #"{"ok":true}"#) }
            if req.path.hasSuffix("/answer") {
                let n = answers.next()
                if n == 3 { sent.blockRequest() }
                return n > 3 ? .json(200, #"{"did":"tick"}"#) : .json(503, "{}")
            }
            if req.auth == "Bearer new" { listed.blockRequest() }
            return .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        defer { srv.stop() }
        let (store, _) = await heard(srv)
        for a in store.asked { await store.answer(a, "Retry it") }
        let refresh = Task { await store.refresh() }
        try await sent.waitEntered()
        let pair = Task { try await store.pair(PairLink(url: srv.url, code: "ABCDE-FGHJK")!, phone: "iPhone") }
        try await listed.waitEntered()
        sent.open()
        await refresh.value
        #expect(store.held.count == 2 && store.done == nil)
        listed.open()
        try await pair.value
        #expect(store.held.isEmpty && answers.next() == 6)
    }

    @Test @MainActor func storeChangedFromReplacedPairingDoesNotDisableNewPairing() async throws {
        let answerGate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") && req.auth == "Bearer tok-old" {
                answerGate.blockRequest()
                return .json(409, #"{"did":"changed"}"#)
            }
            if req.path == "/v1/pair" { return .json(200, #"{"token":"tok-new","name":"studio","device":"d"}"#) }
            if req.method == "DELETE" { return .json(200, #"{"ok":true}"#) }
            return .json(200, #"{"questions":[\#(questionJSON(id: "q-1", seen: "v1"))]}"#)
        }
        defer { answerGate.openAll(); srv.stop() }
        let oldHost = Host(url: srv.url, name: "studio", token: "tok-old", device: "d")
        let store = testStore(StubVault(.success([oldHost])))
        await store.refresh()
        let oldAsk = try #require(store.asked.first)

        let staleAnswer = Task { await store.answer(oldAsk, "Retry it") }
        try await answerGate.waitEntered()
        // Replace the pairing with tok-new (which loads the same q-1 / v1) while old answer is in flight
        try await store.pair(PairLink(url: srv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        answerGate.open()
        _ = await staleAnswer.value
        #expect(!answerGate.timedOut)

        let newAsk = try #require(store.asked.first)
        #expect(newAsk.host.token == "tok-new")
        #expect(srv.requests.first { $0.path == "/v1/pair" }?.auth == "Bearer tok-old")  // so the host doesn't ask about this phone again
        #expect(!store.isStale(newAsk) && store.notes.isEmpty)
    }

    /// The answer to the old pairing's try is about that one, not the answer that has waited since.
    @Test @MainActor func aLateReplyToAnOlderPairingDropsNoAnswerThatWaits() async throws {
        let gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path == "/v1/pair" { return .json(200, #"{"token":"tok-new","name":"studio","device":"d2"}"#) }
            guard req.path.hasSuffix("/answer") else { return .json(200, #"{"questions":[\#(questionJSON())]}"#) }
            guard req.auth == "Bearer tok-old" else { return .init(status: 0, headers: [], body: Data()) }  // out of reach by now
            gate.blockRequest()
            return .json(409, #"{"did":"changed"}"#)
        }
        defer { gate.openAll(); srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "tok-old", device: "d")])))
        await store.refresh()
        let old = try #require(store.asked.first)
        let late = Task { await store.answer(old, "Retry it") }
        try await gate.waitEntered()
        try await store.pair(PairLink(url: srv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        await store.refresh()
        #expect(await store.answer(try #require(store.asked.first), "Leave it"))
        #expect(store.held.map(\.answer) == ["Leave it"])
        gate.open()
        _ = await late.value
        #expect(!gate.timedOut && store.held.map(\.answer) == ["Leave it"])
    }

    @Test @MainActor func storeSlowUnpairDoesNotRemoveReplacementPairing() async throws {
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
        defer { raceGate.openAll(); raceSrv.stop() }
        let hostA = Host(url: raceSrv.url, name: "studio", token: "tok-a", device: "d")
        let raceStore = testStore(StubVault(.success([hostA])))
        let slowUnpair = Task { await raceStore.unpair(hostA) }
        try await raceGate.waitEntered()
        try await raceStore.pair(PairLink(url: raceSrv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        raceGate.open()
        await slowUnpair.value
        #expect(!raceGate.timedOut)
        #expect(raceStore.hosts.map(\.host.token) == ["tok-b"], "stale unpair must never remove the replacement pairing")
    }

    @Test @MainActor func storeUnpairPreservesOtherHostNoticesAndDistinguishesSaveFailure() async throws {
        let srvOk = try LocalHTTP { _ in .json(200, #"{"ok":true}"#) }
        defer { srvOk.stop() }
        let downStatus = Counter()
        let srvDown = try LocalHTTP { req in
            if req.path == "/v1/pair" { return .json(200, #"{"token":"tok-a2","name":"down-host","device":"d"}"#) }
            if req.method == "DELETE" && downStatus.next() == 1 { return .json(500, #"{"error":"down"}"#) }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srvDown.stop() }
        let hostA = Host(url: srvDown.url, name: "down-host", token: "tok-a", device: "d")
        let hostB = Host(url: srvOk.url, name: "ok-host", token: "tok-b", device: "d")
        let vault = StubVault(.success([hostA, hostB]))
        let store = testStore(vault)

        // Unpairing unreachable host A records A's notice; unpairing host B and even re-pairing A's URL must keep A's old-token notice
        await store.unpair(hostA)
        #expect(store.hostNotices[hostA]?.contains("couldn't be told") == true)
        await store.unpair(hostB)
        #expect(store.hosts.isEmpty)
        #expect(store.hostNotices[hostA]?.contains("couldn't be told") == true)
        #expect(store.hostNotices[hostB] == nil)
        try await store.pair(PairLink(url: srvDown.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        #expect(store.hostNotices[hostA]?.contains("couldn't be told") == true, "re-pairing same URL must keep unrevoked old-token notice")
        store.dismissHostNotice(hostA)
        #expect(store.hostNotices.isEmpty)

        // Save failure on unpair keeps host in memory and records save-failure notice; later re-pair clears it
        let srvOkPair = try LocalHTTP { req in
            if req.path == "/v1/pair" { return .json(200, #"{"token":"tok-b2","name":"ok-host","device":"d"}"#) }
            if req.method == "DELETE" { return .json(200, #"{"ok":true}"#) }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srvOkPair.stop() }
        let hostSave = Host(url: srvOkPair.url, name: "ok-host", token: "tok-b", device: "d")
        let saveVault = StubVault(.success([hostSave]))
        let saveStore = testStore(saveVault)
        saveVault.saveAllowed = false
        await saveStore.unpair(hostSave)
        #expect(saveStore.hosts.count == 1)
        let there = Place(host: srvOkPair.url, id: "w"), elsewhere = Place(host: srvDown.url, id: "w")
        saveStore.drafts = [there: Draft(words: "Add a test"), elsewhere: Draft(words: "Kept")]
        #expect(saveStore.hostNotices[hostSave]?.contains("couldn't remove") == true)
        saveVault.saveAllowed = true
        try await saveStore.pair(PairLink(url: srvOkPair.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        #expect(saveStore.hostNotices[hostSave] == nil)
        #expect(saveStore.drafts.keys.map(\.host) == [srvDown.url], "to the host this is a new phone, so a message begun as the old one could be typed twice")
        saveStore.drafts[there] = Draft(words: "Add a test")
        await saveStore.unpair(saveStore.hosts[0].host)
        #expect(saveStore.hosts.isEmpty && saveStore.drafts.keys.map(\.host) == [srvDown.url])
    }

    @Test @MainActor func storeRepairHandlesOldTokenRevocationOn200And401And500() async throws {
        let deleteStatus = Counter()
        let pairSeq = Counter()
        let srv = try LocalHTTP { req in
            if req.method == "DELETE" {
                switch deleteStatus.next() {
                case 1: return .json(200, #"{"ok":true}"#)
                case 2: return .json(401, #"{"error":"unpaired"}"#)  // already revoked: must NOT warn
                default: return .json(500, #"{"error":"down"}"#)     // real failure: must warn
                }
            }
            if req.method == "POST" && req.path == "/v1/pair" {
                return .json(200, #"{"token":"tok-\#(pairSeq.next())","name":"studio","device":"d"}"#)
            }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let initial = Host(url: srv.url, name: "studio", token: "tok-0", device: "d")
        let store = testStore(StubVault(.success([initial])))
        let link = try #require(PairLink(url: srv.url, code: "ABCDE-FGHJK"))

        try await store.pair(link, phone: "iPhone")
        #expect(srv.requests.contains { $0.method == "DELETE" && $0.auth == "Bearer tok-0" })
        #expect(store.hosts.map(\.host.token) == ["tok-1"] && store.hostNotices.isEmpty)

        try await store.pair(link, phone: "iPhone")
        #expect(srv.requests.contains { $0.method == "DELETE" && $0.auth == "Bearer tok-1" })
        #expect(store.hosts.map(\.host.token) == ["tok-2"] && store.hostNotices.isEmpty, "401 on old-token revoke means already revoked, not an error")

        let tok2 = try #require(store.hosts.first?.host)
        try await store.pair(link, phone: "iPhone")
        #expect(store.hosts.map(\.host.token) == ["tok-3"])
        #expect(store.hostNotices[tok2]?.contains("still lists an older pairing") == true)
    }

    @Test @MainActor func consecutiveIdenticalAnswersProduceDistinctDoneNoticeIDs() async throws {
        let srv = try LocalHTTP { req in
            if req.path.hasSuffix("/answer") { return .json(200, #"{"did":"tick"}"#) }
            return .json(200, #"{"questions":[\#(questionJSON(id: "q-1")),\#(questionJSON(id: "q-2"))]}"#)
        }
        defer { srv.stop() }
        let store = testStore(StubVault(.success([Host(url: srv.url, name: "studio", token: "t1", device: "d")])))
        await store.refresh()
        let first = try #require(store.asked.first { $0.q.id == "q-1" })
        let second = try #require(store.asked.first { $0.q.id == "q-2" })
        #expect(await store.answer(first, "Retry it"))
        let firstNotice = try #require(store.done)
        #expect(await store.answer(second, "Retry it"))
        let secondNotice = try #require(store.done)
        #expect(firstNotice.words == secondNotice.words && firstNotice.id != secondNotice.id)
    }

    @Test @MainActor func storeFollowRecoversAutomaticallyFromUnavailableVault() async throws {
        let srv = try LocalHTTP { _ in .json(200, #"{"questions":[\#(questionJSON(id: "q-rec"))]}"#) }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "tok-1", device: "d")
        let lockedVault = StubVault(.failure(.unavailable))
        let store = testStore(lockedVault, every: .milliseconds(50))
        #expect(store.vaultError == .unavailable)

        // Pair refuses while unavailable
        do {
            try await store.pair(PairLink(url: srv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
            Issue.record("pair must refuse when vault is unavailable")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }

        // Start follow() while locked, then unlock vault: follow() reloads and fetches questions automatically
        let task = Task { await store.follow() }
        defer { task.cancel() }
        try await Task.sleep(for: .milliseconds(80))
        lockedVault.loadResult = .success([host])
        for _ in 0..<40 where store.asked.isEmpty {
            try await Task.sleep(for: .milliseconds(50))
        }
        #expect(store.vaultError == nil)
        #expect(store.asked.map(\.q.id) == ["q-rec"])
    }

    @Test @MainActor func storePairSetsPairingFlagAndRejectsConcurrentPair() async throws {
        let gate = AsyncGate()
        let srv = try LocalHTTP { req in
            if req.path == "/v1/pair" {
                gate.blockRequest()
                return .json(200, #"{"token":"tok-1","name":"studio","device":"d"}"#)
            }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { gate.openAll(); srv.stop() }
        let store = testStore(StubVault(.success([])))
        let link = try #require(PairLink(url: srv.url, code: "ABCDE-FGHJK"))

        let first = Task { try await store.pair(link, phone: "iPhone") }
        try await gate.waitEntered()
        #expect(store.pairing)
        do {
            try await store.pair(link, phone: "iPhone")
            Issue.record("concurrent pair should be refused while pairing is in flight")
        } catch {
            if case .refused = error {} else { Issue.record("expected .refused, got \(error)") }
        }
        gate.open()
        try await first.value
        #expect(!gate.timedOut)
        #expect(!store.pairing && store.hosts.count == 1)
    }
}

@Suite struct RunwayTests {
    private func trackJSON(
        id: String, pr: Int? = nil, ref: String = "", title: String = "Change",
        kind: String = "track", say: String = "Being reviewed", waiting: Bool = false,
        stage: String = "Review", pos: Double = 0.3, back: Bool = false,
        at: Double = 1000, since: Double = 500, askedAt: Double = 0, moves: String = "[]"
    ) -> String {
        let prVal = pr.map(String.init) ?? "null"
        return """
        {"id":"\(id)","workspace":"ws-\(id)","pr":\(prVal),"ref":"\(ref)","title":"\(title)","kind":"\(kind)","say":"\(say)","waiting":\(waiting),"stage":"\(stage)","pos":\(pos),"back":\(back),"at":\(at),"since":\(since),"asked_at":\(askedAt),"moves":\(moves)}
        """
    }

    private func mergedJSON(
        id: String, pr: Int = 1, ref: String = "#1", title: String = "Merged",
        at: Double = 1000, checked: Int = 7, part: Int = 0, of: Int = 7,
        summary: String = "All checked", proof: String? = nil
    ) -> String {
        let proofField = proof.map { #","proof":\#($0)"# } ?? ""
        return """
        {"id":"\(id)","pr":\(pr),"ref":"\(ref)","title":"\(title)","at":\(at),"checked":\(checked),"part":\(part),"of":\(of),"summary":"\(summary)"\(proofField)}
        """
    }

    private func runwayResp(_ tracks: [String], merged: [String] = []) -> LocalHTTP.Resp {
        .json(200, #"{"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[\#(tracks.joined(separator: ","))],"merged":[\#(merged.joined(separator: ","))]}"#)
    }

    @Test func runwayDecodesAndHandlesOlderHostsAndUnknownTokens() throws {
        let json = """
        {"stages":["Build","Review","Check","Try it out","Merge"],
         "tracks":[{"id":"shop #1","workspace":"w1","pr":1,"ref":"#1","title":"One","kind":"future_kind","say":"S","waiting":false,"stage":"Build","pos":1.5,"back":false,"at":100,"since":50,"asked_at":0,"moves":[]}],
         "merged":[
           {"id":"shop #2","pr":2,"ref":"#2","title":"With proof","at":200,"checked":1,"part":1,"of":3,"summary":"1 not checked, 1 partly",
            "proof":[{"name":"Does the job","state":"full"},{"name":"Security","state":"part"},{"name":"Speed","state":"unknown"}]},
           {"id":"shop #3","pr":3,"ref":"#3","title":"Older host","at":100,"checked":2,"part":1,"of":4,"summary":"1 not checked, 1 partly"},
           {"id":"shop #4","pr":4,"ref":"#4","title":"Huge of","at":90,"checked":0,"part":0,"of":9223372036854775807,"summary":"No proof recorded"},
           {"id":"shop #5","pr":5,"ref":"#5","title":"Negative of","at":80,"checked":2,"part":1,"of":-5,"summary":"No proof recorded"}
         ]}
        """
        let page = try JSONDecoder().decode(RunwayPage.self, from: Data(json.utf8))
        #expect(page.tracks[0].kind == .track)
        #expect(page.tracks[0].clampedPos == 1.0)
        #expect(page.merged[0].marks == [.full, .part, .none])
        #expect(page.merged[1].proof == nil)
        #expect(page.merged[1].marks == [.full, .full, .part, .none])
        #expect(page.merged[2].marks.count == RunwayPage.Merged.maxMarks)
        #expect(page.merged[3].marks.isEmpty)
    }

    @Test func trackProgressAndVisitWindowMatchTheMacsRules() {
        let moves = [
            RunwayPage.Move(at: 100, from: 0.0, to: 0.3),
            RunwayPage.Move(at: 200, from: 0.3, to: 0.7),
            RunwayPage.Move(at: 300, from: 0.7, to: 0.5),
        ]
        let sentBackTrack = RunwayPage.Track(
            id: "shop #9", workspace: "w", pr: 9, ref: "#9", title: "T",
            kind: .track, say: "Being checked", waiting: false, stage: "Check",
            pos: 0.5, back: true, at: 300, since: 50, asked_at: 0, moves: moves
        )
        // Looked at t=250 (when at 0.7): now at 0.5 -> sent back, not moved forward
        let p250 = sentBackTrack.progress(since: 250)
        #expect(p250.sentBack && !p250.moved && abs(p250.was - 0.5) < 0.001)
        // Looked at t=150 (when at 0.3): now at 0.5 -> moved forward from 0.3, not sent back
        let p150 = sentBackTrack.progress(since: 150)
        #expect(!p150.sentBack && p150.moved && abs(p150.was - 0.3) < 0.001)
        // Looked at t=350 (after last move): stationary
        let p350 = sentBackTrack.progress(since: 350)
        #expect(!p350.sentBack && !p350.moved && abs(p350.was - 0.5) < 0.001)

        // Waiting dependency is never flagged sent back
        let waitingTrack = RunwayPage.Track(
            id: "shop #10", workspace: "w", pr: 10, ref: "#10", title: "W",
            kind: .track, say: "Waiting on #12 to merge", waiting: true, stage: "Check",
            pos: 0.5, back: false, at: 300, since: 50, asked_at: 0, moves: moves
        )
        #expect(!waitingTrack.progress(since: 250).sentBack)

        // Visit window (RWY_GAP = 900s): online visit, periodic updates while watching, and offline visits never advance `seen`
        let first = Runway.looked(now: 100_000, seen: 0, since: 0, fresh: true)
        #expect(first.since == 100_000 - 86_400 && first.seen == 100_000 && first.save)
        let soon = Runway.looked(now: 100_030, seen: first.seen, since: first.since, fresh: true)
        #expect(soon.since == first.since && !soon.save)
        // Watching continuously for 20 minutes updates `seen` every minute so leaving and returning 2m later stays in the same visit.
        let tick1 = Runway.looked(now: 100_600, seen: first.seen, since: first.since, fresh: true)
        let tick2 = Runway.looked(now: 101_200, seen: tick1.seen, since: tick1.since, fresh: true)
        let backSoon = Runway.looked(now: 101_320, seen: tick2.seen, since: tick2.since, fresh: true)
        #expect(backSoon.since == first.since && tick2.seen == 101_200)
        // Offline open 20 minutes later does NOT advance `seen`, so reconnecting 30 minutes later still uses `tick2.seen` (101_200).
        let offline = Runway.looked(now: 102_400, seen: tick2.seen, since: tick2.since, fresh: false)
        #expect(!offline.save && offline.seen == tick2.seen)
        let reconnected = Runway.looked(now: 103_400, seen: offline.seen, since: tick2.since, fresh: true)
        #expect(reconnected.since == tick2.seen && reconnected.seen == 103_400 && reconnected.save)

        // TrackRow elapsed times advance as `now` advances
        let t1 = TrackRow.statusLine(track: sentBackTrack, sentBack: false, now: Date(timeIntervalSince1970: 600))
        let t2 = TrackRow.statusLine(track: sentBackTrack, sentBack: false, now: Date(timeIntervalSince1970: 4200))
        #expect(t1.status == "Being checked, 5m" && t1.had == "9m")
        #expect(t2.status == "Being checked, 1h" && t2.had == "1h")
    }

    @Test func mergedDayFormatsOldMergesAsDatesNeverAWeekAgo() {
        var utc = Calendar(identifier: .gregorian)
        utc.timeZone = .gmt
        let locale = Locale(identifier: "en_US")
        let noon = 1_798_027_200.0  // Wednesday 2026-12-23, 12:00 UTC
        let now = Date(timeIntervalSince1970: noon)
        #expect(Runway.mergedDay(noon - 3600, now: now, in: utc, locale: locale) == "Today")
        #expect(Runway.mergedDay(noon - 24 * 3600, now: now, in: utc, locale: locale) == "Yesterday")
        #expect(Runway.mergedDay(noon - 3 * 86400, now: now, in: utc, locale: locale) == "Sunday")
        let oldSameYear = Runway.mergedDay(noon - 10 * 86400, now: now, in: utc, locale: locale)
        #expect(oldSameYear == "Dec 13" && oldSameYear != "A week ago")
        let oldPrevYear = Runway.mergedDay(noon - 400 * 86400, now: now, in: utc, locale: locale)
        #expect(oldPrevYear.contains("2025") && oldPrevYear != "A week ago")
        #expect(Runway.mergedDay(0, now: now, in: utc, locale: locale) == "")
        #expect(Runway.mergedDay(.nan, now: now, in: utc, locale: locale) == "")
        #expect(Runway.mergedDay(1e30, now: now, in: utc, locale: locale) == "")
    }

    @Test @MainActor func runwayParkedAndUndrivenGoalsControlHeadingAndSubtitle() async throws {
        // 1. A lone parked change needs you and is NOT counted as "Chief has the one change."
        let parkedSrv = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #22", "needs", driven: 1)]) },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #22", pr: 22, ref: "#22", title: "Parked", kind: "parked", say: "Parked. Nothing happens until you unpark it")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { parkedSrv.stop() }
        let s1 = testStore(StubVault(.success([Host(url: parkedSrv.url, name: "studio", token: "t", device: "d")])))
        await s1.refresh()
        #expect(Runway.title(s1) == "One change needs you")
        #expect(Runway.subtitle(tracks: s1.runwayTracks, merged: s1.runwayMerged, goals: s1.goals, since: 1000) == nil)
        #expect(Runway.matchesTrack(s1.runwayTracks[0], since: 1000, query: "needs you"))

        // 2. Urgent goal without Chief when Chief drives nothing -> heading judges goals (never "Nothing needs you").
        let undrivenOnly = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #30", "move", driven: 0)]) },
            runway: { _ in self.runwayResp([]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { undrivenOnly.stop() }
        let s2 = testStore(StubVault(.success([Host(url: undrivenOnly.url, name: "studio", token: "t", device: "d")])))
        await s2.refresh()
        #expect(Runway.title(s2) == "One goal ready for you")
        #expect(Runway.subtitle(tracks: s2.runwayTracks, merged: s2.runwayMerged, goals: s2.goals, since: 1000) == "Chief isn't driving anything yet.")

        // 3. Calm Chief track + urgent undriven goal -> "Chief needs nothing from you" + count under it.
        let mixed = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #30", "move", driven: 0), goalJSON("shop #31", "track", driven: 1)]) },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #31", pr: 31, ref: "#31", title: "Calm", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { mixed.stop() }
        let s3 = testStore(StubVault(.success([Host(url: mixed.url, name: "studio", token: "t", device: "d")])))
        await s3.refresh()
        #expect(Runway.title(s3) == "Chief needs nothing from you")
        #expect(Runway.subtitle(tracks: s3.runwayTracks, merged: s3.runwayMerged, goals: s3.goals, knowsRunway: s3.knowsRunway, since: 1000) == "Chief has the one change. 1 goal without Chief could use a look.")

        // 4. Two-PR stack with 1 calm Chief track and 1 urgent undriven sibling (goal has driven=1, kind=move) -> heading surfaces it.
        let partialStack = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #1", "move", driven: 1)]) },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #1", pr: 1, ref: "#1", title: "Part 1", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { partialStack.stop() }
        let s4 = testStore(StubVault(.success([Host(url: partialStack.url, name: "studio", token: "t", device: "d")])))
        await s4.refresh()
        #expect(Runway.title(s4) == "One goal ready for you")

        // 5. Failed /v1/loft never yields "Nothing needs you" (with or without calm tracks).
        let failedLoftCalm = try LocalHTTP(
            loft: { _ in .json(500, "{}") },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #9", pr: 9, ref: "#9", title: "Calm", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        let failedLoftEmpty = try LocalHTTP(
            loft: { _ in .json(500, "{}") },
            runway: { _ in self.runwayResp([]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { failedLoftCalm.stop(); failedLoftEmpty.stop() }
        let s5 = testStore(StubVault(.success([Host(url: failedLoftCalm.url, name: "studio", token: "t", device: "d")])))
        await s5.refresh()
        #expect(Runway.title(s5) == "No questions that it knows of")
        let s6 = testStore(StubVault(.success([Host(url: failedLoftEmpty.url, name: "studio", token: "t", device: "d")])))
        await s6.refresh()
        #expect(Runway.title(s6) == "No questions that it knows of")

        // 6. Delayed /v1/loft while calm /v1/runway already arrived says "Checking your hosts", not "Nothing needs you".
        let loftGate = AsyncGate()
        let slowLoft = try LocalHTTP(
            loft: { _ in loftGate.blockRequest(); return loftJSON([goalJSON("shop #9", "track", driven: 1)]) },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #9", pr: 9, ref: "#9", title: "Calm", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { loftGate.openAll(); slowLoft.stop() }
        let s7 = testStore(StubVault(.success([Host(url: slowLoft.url, name: "studio", token: "t", device: "d")])))
        let refreshTask = Task { await s7.refresh() }
        try await loftGate.waitEntered()
        for _ in 0..<200 where s7.runwayTracks.isEmpty || s7.unheard { try await Task.sleep(for: .milliseconds(10)) }
        #expect(Runway.title(s7) == "Checking your hosts")
        loftGate.open()
        await refreshTask.value
        #expect(Runway.title(s7) == "Nothing needs you")

        // 7. Each guard on "Chief isn't driving anything yet." holds on its own:
        // (a) failed /v1/runway with driven=0 goals -> nil
        let failedRunwayUndriven = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #40", "track", driven: 0)]) },
            runway: { _ in .json(404, "{}") }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        // (b) successful empty /v1/runway with driven=1 goal -> nil
        let emptyRunwayDriven = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #41", "track", driven: 1)]) },
            runway: { _ in self.runwayResp([]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        // (c) heading never undercounts when more driven goals are ready than ready tracks (1 ready track, 3 ready driven goals)
        let threeReady = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #1", "move", driven: 1), goalJSON("shop #2", "move", driven: 1), goalJSON("shop #3", "move", driven: 1)]) },
            runway: { _ in self.runwayResp([
                self.trackJSON(id: "shop #1", pr: 1, ref: "#1", title: "A", kind: "move"),
                self.trackJSON(id: "shop #2", pr: 2, ref: "#2", title: "B", kind: "track"),
                self.trackJSON(id: "shop #3", pr: 3, ref: "#3", title: "C", kind: "track"),
            ]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { failedRunwayUndriven.stop(); emptyRunwayDriven.stop(); threeReady.stop() }
        let s8 = testStore(StubVault(.success([Host(url: failedRunwayUndriven.url, name: "studio", token: "t", device: "d")])))
        await s8.refresh()
        #expect(!s8.knowsRunway && Runway.subtitle(tracks: s8.runwayTracks, merged: s8.runwayMerged, goals: s8.goals, knowsRunway: s8.knowsRunway, since: 1000) == nil)
        let s9 = testStore(StubVault(.success([Host(url: emptyRunwayDriven.url, name: "studio", token: "t", device: "d")])))
        await s9.refresh()
        #expect(s9.knowsRunway && Runway.subtitle(tracks: s9.runwayTracks, merged: s9.runwayMerged, goals: s9.goals, knowsRunway: s9.knowsRunway, since: 1000) == nil)
        let s10 = testStore(StubVault(.success([Host(url: threeReady.url, name: "studio", token: "t", device: "d")])))
        await s10.refresh()
        #expect(Runway.title(s10) == "3 goals ready for you")

        // (d) equivalent off-track and needs-you cases with more driven goals than matching tracks
        let twoOff = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #1", "off", driven: 1), goalJSON("shop #2", "off", driven: 1)]) },
            runway: { _ in self.runwayResp([
                self.trackJSON(id: "shop #1", pr: 1, ref: "#1", title: "A", kind: "off"),
                self.trackJSON(id: "shop #2", pr: 2, ref: "#2", title: "B", kind: "track"),
            ]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        let twoNeeds = try LocalHTTP(
            loft: { _ in loftJSON([goalJSON("shop #1", "needs", driven: 1), goalJSON("shop #2", "needs", driven: 1)]) },
            runway: { _ in self.runwayResp([
                self.trackJSON(id: "shop #1", pr: 1, ref: "#1", title: "A", kind: "needs"),
                self.trackJSON(id: "shop #2", pr: 2, ref: "#2", title: "B", kind: "track"),
            ]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { twoOff.stop(); twoNeeds.stop() }
        let s11 = testStore(StubVault(.success([Host(url: twoOff.url, name: "studio", token: "t", device: "d")])))
        await s11.refresh()
        #expect(Runway.title(s11) == "2 goals off track")
        let s12 = testStore(StubVault(.success([Host(url: twoNeeds.url, name: "studio", token: "t", device: "d")])))
        await s12.refresh()
        #expect(Runway.title(s12) == "2 goals need you")
    }

    @Test @MainActor func runwayReportsAgeWhenCachedLoftIsSlowOrFails() async throws {
        let oldDate = Date.now.addingTimeInterval(-3 * 3600)
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }
        let savedLoft = try JSONDecoder().decode(LoftPage.self, from: Data(#"{"goals":[{\#(goalJSON("shop #1", "move", driven: 1).dropFirst())],"shipped":[],"decided":[],"confidence":"bold"}"#.utf8))

        // Slow /v1/loft while /v1/runway and /v1/questions already answered: runwayAsOf surfaces the stale cached Loft age.
        let loftGate = AsyncGate()
        let slowSrv = try LocalHTTP(
            loft: { _ in loftGate.blockRequest(); return loftJSON([]) },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #9", pr: 9, ref: "#9", title: "Calm", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { loftGate.openAll(); slowSrv.stop() }
        let h1 = Host(url: slowSrv.url, name: "studio", token: "t", device: "d1")
        known.keep(savedLoft, "loft", h1, at: oldDate)
        let s1 = Store(vault: StubVault(.success([h1])), known: known, every: .seconds(600))
        let task = Task { await s1.refresh() }
        try await loftGate.waitEntered()
        for _ in 0..<200 where !s1.hasFreshRunway || s1.unheard { try await Task.sleep(for: .milliseconds(10)) }
        try #require(s1.hasFreshRunway && !s1.unheard)
        #expect(s1.runwayAsOf != nil, "stale cached Loft must surface its age while /v1/loft is slow")
        loftGate.open()
        await task.value
        #expect(s1.runwayAsOf == nil)

        // Failing /v1/loft over a stale cached Loft still surfaces its age via runwayAsOf.
        let failSrv = try LocalHTTP(
            loft: { _ in .json(500, "{}") },
            runway: { _ in self.runwayResp([self.trackJSON(id: "shop #9", pr: 9, ref: "#9", title: "Calm", kind: "track")]) }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        defer { failSrv.stop() }
        let h2 = Host(url: failSrv.url, name: "studio", token: "t", device: "d2")
        known.keep(savedLoft, "loft", h2, at: oldDate)
        let s2 = Store(vault: StubVault(.success([h2])), known: known, every: .seconds(600))
        await s2.refresh()
        #expect(s2.runwayAsOf != nil, "failing /v1/loft over cached goals must surface the stale age")
    }

    @Test @MainActor func hasFreshRunwayRequiresFreshRunwayFetchNotJustFreshQuestions() async throws {
        let runwayCalls = Counter()
        let srv = try LocalHTTP(
            loft: { _ in loftJSON([]) },
            runway: { _ in
                if runwayCalls.next() == 1 {
                    return LocalHTTP.Resp.json(200, #"{"stages":["Build","Review","Check","Try it out","Merge"],"tracks":[\#(self.trackJSON(id: "shop #5", pr: 5, ref: "#5", title: "Cached"))],"merged":[]}"#, headers: [("ETag", #""rwy-1""#)])
                }
                return LocalHTTP.Resp(status: 304, headers: [("ETag", #""rwy-1""#)], body: Data())
            }
        ) { _ in .json(200, #"{"questions":[]}"#) }
        let known = Known(name: "test-" + UUID().uuidString)
        defer { srv.stop(); try? FileManager.default.removeItem(at: known.root) }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d")

        let first = Store(vault: StubVault(.success([host])), known: known, every: .seconds(600))
        await first.refresh()
        #expect(first.hasFreshRunway)
        first.rest()
        #expect(!first.hasFreshRunway, "backgrounding clears Runway freshness until /v1/runway answers again")
        // Resuming with 304 Not Modified restores hasFreshRunway.
        await first.refresh()
        #expect(first.hasFreshRunway, "304 on /v1/runway after rest() restores freshness")

        // Fresh questions + cached Runway + failing /v1/runway must NOT count as fresh Runway.
        let badRunway = try LocalHTTP(loft: { _ in loftJSON([]) }, runway: { _ in .json(500, "{}") }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { badRunway.stop() }
        let host2 = Host(url: badRunway.url, name: "studio", token: "t", device: "d2")
        known.keep(RunwayPage(stages: ["Build", "Review", "Check", "Try it out", "Merge"], tracks: first.runwayTracks.map(\.track), merged: []), "runway", host2)
        let second = Store(vault: StubVault(.success([host2])), known: known, every: .seconds(600))
        await second.refresh()
        #expect(second.hosts[0].fresh && second.hosts[0].runway != nil && !second.hasFreshRunway)
    }

    @Test @MainActor func runwayMergesTwoHostsOrdersTracksAndSetsHeading() async throws {
        let a = try LocalHTTP(runway: { _ in
            self.runwayResp(
                [
                    self.trackJSON(id: "shop #50", pr: 50, ref: "#50", title: "Later build", kind: "track", stage: "Build", pos: 0.1),
                    self.trackJSON(id: "shop #10", pr: 10, ref: "#10", title: "Shared PR", kind: "track", stage: "Check", pos: 0.5),
                    self.trackJSON(id: "shop #101", pr: 101, ref: "#101", title: "Stale merged track", kind: "move", stage: "Merge", pos: 0.9),
                    self.trackJSON(id: "shop local", title: "Host A local", kind: "track", stage: "Review", pos: 0.3),
                ],
                merged: [
                    self.mergedJSON(id: "shop #100", pr: 100, ref: "#100", title: "First", at: 505, checked: 0, part: 0, of: 7, summary: "No proof recorded"),
                ]
            )
        }) { _ in .json(200, #"{"questions":[]}"#) }
        let b = try LocalHTTP(runway: { _ in
            self.runwayResp(
                [
                    self.trackJSON(id: "shop #10", pr: 10, ref: "#10", title: "Shared PR", kind: "needs", say: "Waiting on your answer", stage: "Check", pos: 0.5),
                    self.trackJSON(id: "shop #20", pr: 20, ref: "#20", title: "Earlier build", kind: "track", stage: "Build", pos: 0.1),
                    self.trackJSON(id: "shop local", title: "Host B local", kind: "track", stage: "Review", pos: 0.3),
                ],
                merged: [
                    self.mergedJSON(id: "shop #100", pr: 100, ref: "#100", title: "First", at: 500, checked: 7, part: 0, of: 7, summary: "All checked"),
                    self.mergedJSON(id: "shop #101", pr: 101, ref: "#101", title: "Newest", at: 900),
                ]
            )
        }) { _ in .json(200, #"{"questions":[]}"#) }
        defer { a.stop(); b.stop() }

        let hosts = [Host(url: a.url, name: "a", token: "t", device: "da"), Host(url: b.url, name: "b", token: "t", device: "db")]
        let store = testStore(StubVault(.success(hosts)))
        await store.refresh()

        // Earliest stage first, then highest PR number; shared PR #10 deduplicates to urgent copy; PR #101 merged on host B is excluded from tracks; non-PR local workspaces both stay.
        #expect(store.runwayTracks.map(\.track.title) == ["Later build", "Earlier build", "Host A local", "Host B local", "Shared PR"])
        #expect(store.runwayTracks.last?.track.kind == .needs && store.runwayTracks.last?.host.name == "b")
        // Merged newest first; recorded proof survives even when another host reports a slightly later timestamp with no proof.
        #expect(store.runwayMerged.map(\.id) == ["shop #101", "shop #100"])
        #expect(store.runwayMerged.last?.checked == 7 && store.runwayMerged.last?.at == 505 && store.runwayMerged.last?.summary == "All checked")
        // Heading reflects urgent track even with no open question.
        #expect(Runway.title(store) == "One change needs you")
        #expect(Runway.subtitle(tracks: store.runwayTracks, merged: store.runwayMerged, since: 600) == "Chief has the other 4 changes. 1 merged since you last looked.")
    }

    @Test @MainActor func runwaySearchAndElapsedCoverTracksMergedProofAndEdgeValues() {
        let host = Host(url: URL(string: "https://studio.example.ts.net")!, name: "studio", token: "t", device: "d")
        let track = RunwayPage.Track(
            id: "shop #41", workspace: "w", pr: 41, ref: "#41", title: "Fix retry queue",
            kind: .track, say: "Being reviewed", waiting: false, stage: "Review",
            pos: 0.3, back: true, at: 300, since: 50, asked_at: 0,
            moves: [RunwayPage.Move(at: 300, from: 0.7, to: 0.3)]
        )
        let item = Store.RunwayItem(host: host, track: track)
        #expect(Runway.matchesTrack(item, since: 200, query: "sent back review"))
        #expect(Runway.matchesTrack(item, since: 200, query: "#41 retry"))
        #expect(!Runway.matchesTrack(item, since: 200, query: "webhooks"))

        let merged = RunwayPage.Merged(
            id: "shop #91", pr: 91, ref: "#91", title: "Ship payment webhooks",
            at: 1000, checked: 5, part: 1, of: 7, summary: "Security not checked, 1 partly",
            proof: [.init(name: "Does the job", state: .full), .init(name: "Security", state: .none), .init(name: "Speed", state: .part)]
        )
        let unverified = RunwayPage.Merged(
            id: "shop #88", pr: 88, ref: "#88", title: "Update changelog wording",
            at: 900, checked: 0, part: 0, of: 7, summary: "No proof recorded",
            proof: [.init(name: "Does the job", state: .none), .init(name: "Security", state: .none)]
        )
        #expect(Runway.matchesMerged(merged, query: "security not checked"))
        #expect(Runway.matchesMerged(merged, query: "#91 webhooks"))
        #expect(Runway.matchesMerged(merged, query: "speed partly"))
        #expect(!Runway.matchesMerged(merged, query: "refunds"))
        #expect(!Runway.matchesMerged(unverified, query: "security"), "unchecked rows with No proof recorded don't false-match quality names")

        let movedLabel = TrackRow.accessibilityLabel(track: track, hostName: "studio", showHost: true, moved: true, status: "Being reviewed, 5m", had: "1h", since: 100, now: Date(timeIntervalSince1970: 700))
        let stillLabel = TrackRow.accessibilityLabel(track: track, hostName: "studio", showHost: false, moved: false, status: "Being reviewed, 5m", had: "1h", since: 100, now: Date(timeIntervalSince1970: 700))
        #expect(movedLabel.contains("moved since 10m ago") && movedLabel.contains("on studio"))
        #expect(!stillLabel.contains("moved since") && !stillLabel.contains("on studio"))

        #expect(Runway.elapsed(-5) == "" && Runway.elapsed(0) == "" && Runway.elapsed(.nan) == "" && Runway.elapsed(1e30) == "")
        #expect(Runway.elapsed(30) == "<1m" && Runway.elapsed(720) == "12m" && Runway.elapsed(7300) == "2h" && Runway.elapsed(200_000) == "2d")
    }

    @Test @MainActor func runwayCacheSurvivesRestartAndDropsOnRevoke() async throws {
        let srv = try LocalHTTP(runway: { _ in self.runwayResp([self.trackJSON(id: "shop #5", pr: 5, ref: "#5", title: "Cached change")]) }) { _ in
            .json(200, #"{"questions":[]}"#)
        }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d")
        let known = Known(name: "test-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: known.root) }

        let first = Store(vault: StubVault(.success([host])), known: known, every: .seconds(600))
        await first.refresh()
        #expect(first.runwayTracks.map(\.track.title) == ["Cached change"])
        srv.stop()

        // Reloading Store against a stopped host restores Runway from cache.
        let second = Store(vault: StubVault(.success([host])), known: known, every: .seconds(600))
        #expect(second.runwayTracks.map(\.track.title) == ["Cached change"])
        await second.refresh()
        #expect(second.offline && Runway.title(second) == "Can't reach your host")
        #expect(second.runwayTracks.map(\.track.title) == ["Cached change"])

        // A 401 drops the cached Runway page too.
        let revoked = try LocalHTTP(runway: { _ in .json(401, "{}") }) { _ in .json(401, "{}") }
        defer { revoked.stop() }
        let revHost = Host(url: revoked.url, name: "studio", token: "t", device: "d2")
        known.keep(RunwayPage(stages: ["Build", "Review", "Check", "Try it out", "Merge"], tracks: first.runwayTracks.map(\.track), merged: []), "runway", revHost)
        let third = Store(vault: StubVault(.success([revHost])), known: known, every: .seconds(600))
        #expect(third.runwayTracks.count == 1)
        await third.refresh()
        #expect(third.hosts[0].trouble == .unpaired && third.runwayTracks.isEmpty)
        #expect(known.last(RunwayPage.self, "runway", revHost) == nil)
    }

    @Test func chiefChatTabsAPIAddListAndClose() async throws {
        let srv = try LocalHTTP { req in
            if req.method == "POST", req.path == "/v1/chief/tabs" {
                return .json(200, #"{"did":"created","rev":2,"tab":{"id":"tab-1","title":"Tab 2"},"tabs":[{"id":"main","title":"Main"},{"id":"tab-1","title":"Tab 2"}]}"#)
            }
            if req.method == "POST", req.path == "/v1/chief/tabs/reorder" {
                return .json(200, #"{"did":"reordered","rev":3,"tabs":[{"id":"tab-1","title":"Tab 2"},{"id":"main","title":"Main"}]}"#)
            }
            if req.method == "POST", req.path == "/v1/chief/tabs/fork" {
                return .json(200, #"{"did":"forked","rev":4,"tab":{"id":"tab-2","title":"Main (fork)"},"tabs":[{"id":"tab-1","title":"Tab 2"},{"id":"main","title":"Main"},{"id":"tab-2","title":"Main (fork)"}]}"#)
            }
            if req.method == "DELETE", req.path == "/v1/chief/tabs/tab-1" {
                return .json(200, #"{"did":"closed","rev":5,"tabs":[{"id":"main","title":"Main"}]}"#)
            }
            if req.path.hasPrefix("/v1/chief/turns/") {
                return .json(200, #"{"turn":"t1","rev":2,"state":"running","text":"","status":"Thinking","steps":[],"options":[],"approvals":[],"tabs_rev":4,"selected":"tab-1","select_seq":3,"tabs":[{"id":"main","title":"Main","running":true,"asking":false,"reply_at":0},{"id":"tab-1","title":"Tab 2","running":false,"asking":false,"reply_at":0}]}"#)
            }
            if req.path.hasPrefix("/v1/chief") {
                return .json(200, #"{"tab":"tab-1","tabs_rev":2,"selected":"tab-1","select_seq":2,"tabs":[{"id":"main","title":"Main","running":true,"asking":false,"reply_at":0},{"id":"tab-1","title":"Tab 2","running":false,"asking":true,"reply_at":123.5}],"messages":[]}"#)
            }
            return .json(200, #"{"questions":[]}"#)
        }
        defer { srv.stop() }
        let host = Host(url: srv.url, name: "studio", token: "t", device: "d")

        let created = try await API.addChatTab(host)
        #expect(created.tab.id == "tab-1" && created.tabs.map(\.id) == ["main", "tab-1"] && created.rev == 2)

        let got = try #require(try await API.chief(host, tab: "tab-1", etag: nil))
        #expect(got.0.tab == "tab-1" && got.0.tabs_rev == 2 && got.0.selected == "tab-1" && got.0.select_seq == 2 && got.0.tabs?.count == 2)
        #expect(got.0.tabs?[0].running == true && got.0.tabs?[1].asking == true && got.0.tabs?[1].reply_at == 123.5)

        let polled = try #require(try await API.turn(host, "t1", tab: "main", after: 1, tabsRev: 2))
        #expect(polled.tabs_rev == 4 && polled.selected == "tab-1" && polled.select_seq == 3 && polled.tabs?.count == 2)

        let reordered = try await API.reorderChatTabs(host, order: ["tab-1", "main"])
        #expect(reordered.tabs.map(\.id) == ["tab-1", "main"] && reordered.rev == 3)

        let forked = try await API.forkChatTab(host, from: "main")
        #expect(forked.tab.id == "tab-2" && forked.tab.title == "Main (fork)" && forked.tabs.map(\.id) == ["tab-1", "main", "tab-2"] && forked.rev == 4)

        let closed = try await API.closeChatTab(host, "tab-1")
        #expect(closed.tabs.map(\.id) == ["main"] && closed.rev == 5)

        let sample = [ChatTab.main, ChatTab(id: "tab-1", title: "A", running: false, asking: true, reply_at: 1), ChatTab(id: "tab-2", title: "B", running: false, asking: false, reply_at: 2)]
        let moved = try #require(ChiefTabMetaSync.reordered(sample, moving: "tab-2", to: 0))
        #expect(moved.map(\.id) == ["tab-2", "main", "tab-1"] && moved[2].asking == true)
        #expect(ChiefTabMetaSync.reordered(sample, moving: "main", to: 0) == nil)
        #expect(ChiefTabMetaSync.reordered(sample, moving: "tab-99", to: 1) == nil)

        let s1 = Saying.next("Hi", after: nil, tab: "tab-1")
        let s2 = Saying.next("Hi", after: s1, tab: "tab-1")
        let s3 = Saying.next("Hi", after: s1, tab: "main")
        #expect(s1.id == s2.id && s1.id != s3.id)
    }

    @Test func chiefTabMetaSyncRejectsStaleRevZeroDefersBootAndPrunesAll() throws {
        let main = ChatTab(id: "main", title: "Main", running: false, asking: false, reply_at: 10)
        let t1 = ChatTab(id: "tab-1", title: "Tab 2", running: false, asking: false, reply_at: 20)
        var lastRev = 0, booted = false, lastSeq = 0
        var seen: [String: Double] = ["tab-stale": 5]

        // 1. Pre-refresh addTab (selectSeq == nil) advances rev without booting select_seq and prunes seenReplyAt
        let preBoot = try #require(ChiefTabMetaSync.apply(
            hostTabs: [main, t1], rev: 2, selected: nil, selectSeq: nil,
            activeTab: "main", selectedTab: "main",
            lastTabsRev: &lastRev, tabsBooted: &booted, lastSelectSeq: &lastSeq,
            seenReplyAt: &seen, trackedKeys: ["main", "tab-1", "tab-stale"]
        ))
        #expect(!booted && lastRev == 2 && preBoot.prunedIDs == ["tab-stale"] && seen["tab-stale"] == nil && preBoot.selectTabID == nil)

        // 2. Stale rev 0 and lower rev 1 snapshots are rejected once lastRev > 0
        let staleZero = ChiefTabMetaSync.apply(
            hostTabs: [main], rev: 0, selected: "main", selectSeq: 5,
            activeTab: "main", selectedTab: "tab-1",
            lastTabsRev: &lastRev, tabsBooted: &booted, lastSelectSeq: &lastSeq,
            seenReplyAt: &seen, trackedKeys: ["main", "tab-1"]
        )
        #expect(staleZero == nil && lastRev == 2 && !booted)

        // 3. First real refresh with historical select_seq == 5 boots without jumping to old selection
        let bootRes = try #require(ChiefTabMetaSync.apply(
            hostTabs: [main, t1], rev: 2, selected: "main", selectSeq: 5,
            activeTab: "tab-1", selectedTab: "tab-1",
            lastTabsRev: &lastRev, tabsBooted: &booted, lastSelectSeq: &lastSeq,
            seenReplyAt: &seen, trackedKeys: ["main", "tab-1"]
        ))
        #expect(booted && lastSeq == 5 && bootRes.selectTabID == nil)

        // 4. Newer Chief selection (select_seq == 6) switches tab and prunes removed tabs
        let sw = try #require(ChiefTabMetaSync.apply(
            hostTabs: [main], rev: 3, selected: "main", selectSeq: 6,
            activeTab: "tab-1", selectedTab: "tab-1",
            lastTabsRev: &lastRev, tabsBooted: &booted, lastSelectSeq: &lastSeq,
            seenReplyAt: &seen, trackedKeys: ["main", "tab-1"]
        ))
        #expect(sw.selectTabID == "main" && sw.prunedIDs == ["tab-1"] && seen["tab-1"] == nil && lastRev == 3 && lastSeq == 6)
    }
}
