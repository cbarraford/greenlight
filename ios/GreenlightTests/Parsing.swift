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
    private let handler: @Sendable (Req) -> Resp
    var url: URL { URL(string: "http://127.0.0.1:\(port)")! }
    var requests: [Req] { lock.withLock { _requests } }

    private let pages: Bool

    /// `pages`: it's asked for its goals and its board too. Without them it only has questions.
    init(pages: Bool = false, _ handler: @escaping @Sendable (Req) -> Resp) throws {
        (self.pages, self.handler) = (pages, handler)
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
        let resp = !pages && ["/v1/loft", "/v1/center"].contains(req.path) ? .json(404, "{}") : handler(req)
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
@MainActor private func testStore(_ vault: any HostVault) -> Store { Store(vault: vault, known: Known(name: "test-" + UUID().uuidString), every: .seconds(600)) }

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

    @Test func chiefsRepliesReadWhatTheHostSends() throws {
        let page = try JSONDecoder().decode(API.Chat.self, from: Data("""
            {"messages":[{"id":"d:1","kind":"you","text":"Hi","at":1700000000,"about":"","lost":null,"decided":null,"reply":
              {"turn":"0a","rev":4,"state":"running","text":"Looking","status":"Reading","steps":[{"title":"Read the board","ok":null}],"options":["Yes"],
               "approvals":[{"id":"b1","tool":"Bash","what":"ls","held":false}]}},
             {"id":"d:2","kind":"you","text":"Hi","at":1700000001,"about":"","lost":"unsure","decided":null,"reply":null}]}
            """.utf8))
        #expect(page.messages[0].reply?.over == false && page.messages[0].reply?.approvals.first?.what == "ls")
        #expect(page.messages[1].lost == "unsure" && page.messages[1].reply == nil)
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
        for other in [Message(seen: "g", key: nil, text: "go"), Message(seen: "f", key: "1", text: nil), Message(seen: "f", key: nil, text: "stop")] { #expect(!m.same(other)) }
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

        let store = testStore(vault)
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
        let store = testStore(StubVault(.success([host])))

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
        let store = testStore(StubVault(.success([host])))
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
        let store2 = testStore(StubVault(.success([Host(url: srv2.url, name: "s2", token: "t2", device: "d")])))
        await store2.refresh()
        let a2 = try #require(store2.asked.first)
        #expect(await store2.answer(a2, "Retry it") == true)
        #expect(store2.notes.isEmpty)
        #expect(store2.done?.words == "That was already settled.")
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
        let srv = try LocalHTTP(pages: true) { req in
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
        defer { srv.stop() }
        let (store, host) = await heard(srv), known = store.known
        func stored() -> [Bool] { [known.last([Question].self, "questions", host) != nil, known.last(LoftPage.self, "loft", host) != nil, known.last(BoardPage.self, "board", host) != nil] }
        #expect(stored() == [true, true, true])

        let first = try #require(store.asked.first), answer = Task { await store.answer(first, "Retry it") }
        await sent.waitEntered()
        let refresh = Task { await store.refresh() }
        await board.waitEntered()
        while store.hosts[0].trouble != .unpaired { try await Task.sleep(for: .milliseconds(10)) }
        await board.open()
        await sent.open()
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
        #expect(await store.unpair(host) == .done)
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
        #expect(age(store.asOf, is: 30) && age(store.oldest([store.hosts[0].boardPage.at]), is: 40))

        #expect(await store.answer(try #require(store.asked.first), "Retry it"))
        let after = try #require(known.last([Question].self, "questions", host))
        #expect(after.page.map(\.id) == ["q-2"] && age(after.at, is: 5))
        await store.refresh()
        #expect(store.offline && age(store.asOf, is: 30))
        await store.refresh()  // it has questions again, and still not its goals or its board
        #expect(!store.offline && !store.loading && store.hosts[0].trouble == nil)
        #expect(age(store.asOf, is: 30) && age(store.oldest([store.hosts[0].boardPage.at]), is: 40))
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
        let last = try #require(store.asked.last), before = store.counted
        await store.answer(last, "Retry it")
        #expect(!store.loading && store.counted != before, "the badge has one less to count")
        let holding = store.counted
        store.takeBack(try #require(store.held.first))
        #expect(!store.loading && store.counted != holding && store.asked.count == 2)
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
        await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON().utf8))
        #expect(await store.answer(Store.Asked(host: host, q: new), "Retry it"))
        #expect(store.loading, "what the app has of this host isn't current")
        await gate.open()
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
        await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON(seen: "v2").utf8))
        #expect(await store.answer(Store.Asked(host: host, q: new), "Retry it"))
        #expect(store.loading)
        await gate.open()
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
        await gate.waitEntered()
        let new = try JSONDecoder().decode(Question.self, from: Data(questionJSON(id: "q-2").utf8))
        await store.answer(Store.Asked(host: host, q: new), "Retry it")
        #expect(store.held.count == 1)
        await gate.open()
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
        await sent.waitEntered()
        let pair = Task { try await store.pair(PairLink(url: srv.url, code: "ABCDE-FGHJK")!, phone: "iPhone") }
        await listed.waitEntered()
        await sent.open()
        await refresh.value
        #expect(store.held.count == 2 && store.done == nil)
        await listed.open()
        try await pair.value
        #expect(store.held.isEmpty && answers.next() == 6)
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
        let raceStore = testStore(raceVault)
        let slowUnpair = Task { await raceStore.unpair(hostA) }
        await raceGate.waitEntered()
        // Pair a new token for the same URL while slowUnpair's DELETE is still in flight
        try await raceStore.pair(PairLink(url: raceSrv.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        await raceGate.open()
        _ = await slowUnpair.value
        #expect(raceStore.hosts.map(\.host.token) == ["tok-b"], "stale unpair must never remove the replacement pairing")

        // 2. Save failure on unpair must keep host in memory and return .notSaved (not .untold)
        let saveVault = StubVault(.success([Host(url: srvFast.url, name: "fast", token: "tok-1", device: "d")]))
        let saveStore = testStore(saveVault)
        saveVault.saveAllowed = false
        let res = await saveStore.unpair(saveStore.hosts[0].host)
        #expect(res == .notSaved)
        #expect(saveStore.hosts.count == 1)
        #expect(saveStore.hostNotice?.contains("couldn't remove") == true)

        // 3. Re-pairing an already paired URL revokes the old token on the server
        saveVault.saveAllowed = true
        try await saveStore.pair(PairLink(url: srvFast.url, code: "ABCDE-FGHJK")!, phone: "iPhone")
        #expect(srvFast.requests.contains { $0.method == "DELETE" && $0.auth == "Bearer tok-1" })
        #expect(saveStore.hosts.map(\.host.token) == ["tok-2"])

        // 4. Consecutive identical done notices have distinct IDs so .task(id:) restarts
        let n1 = Store.Notice(words: "Answered: Retry it")
        let n2 = Store.Notice(words: "Answered: Retry it")
        #expect(n1.id != n2.id)

        // 5. Unavailable vault refuses pair until reloadVault() recovers
        let lockedVault = StubVault(.failure(.unavailable))
        let lockedStore = testStore(lockedVault)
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
