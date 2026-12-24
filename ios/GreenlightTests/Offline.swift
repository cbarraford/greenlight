import Foundation
import Testing
@testable import Greenlight

@Suite struct Offline {
    private func host(_ device: String) throws -> Host { Host(url: try #require(URL(string: "https://\(device.count).example.ts.net")), name: "studio", token: "secret-token", device: device) }
    private func question(_ id: String, seen: String) throws -> Question {
        try JSONDecoder().decode(Question.self, from: Data(#"{"id":"\#(id)","seen":"\#(seen)","question":"?","asked":5,"options":[]}"#.utf8))
    }

    @Test func aPageOutlivesTheAppWithItsDate() throws {
        let known = Known(name: "test-" + UUID().uuidString), h = try host("../../a"), other = try host("b")
        defer { try? FileManager.default.removeItem(at: known.root) }
        #expect(known.last([Question].self, "questions", h) == nil)
        known.keep([try question("q", seen: "f")], "questions", h)
        let first = try #require(known.last([Question].self, "questions", h))
        #expect(first.page.map(\.id) == ["q"])
        #expect(abs(first.at.timeIntervalSinceNow) < 5)
        #expect(known.last([Question].self, "questions", other) == nil)

        // every file is inside the folder, whatever a host calls itself, and none has the token
        let files = try #require(FileManager.default.enumerator(at: known.root, includingPropertiesForKeys: nil)?.allObjects as? [URL]).filter { !$0.hasDirectoryPath }
        #expect(files.count == 1)
        #expect(try !String(contentsOf: files[0], encoding: .utf8).contains("secret-token"))

        // the same again only moves its date
        try FileManager.default.setAttributes([.modificationDate: Date.now - 900], ofItemAtPath: files[0].path)
        #expect(try #require(known.last([Question].self, "questions", h)).at < .now - 800)
        known.keep([Question]?.none, "questions", h)
        #expect(try #require(known.last([Question].self, "questions", h)).at > .now - 5)

        known.forget(h)
        #expect(known.last([Question].self, "questions", h) == nil)
    }

    @Test func oldWorkspacesGoAndTheRestStays() throws {
        let known = Known(name: "test-" + UUID().uuidString), h = try host("a")
        defer { try? FileManager.default.removeItem(at: known.root) }
        for name in ["space old", "space new", "loft"] { known.keep(["x"], name, h) }
        for name in ["space%20old", "loft"] { try FileManager.default.setAttributes([.modificationDate: Date.now - 8 * 86400], ofItemAtPath: known.root.appending(path: "a").path + "/" + name) }
        known.prune(h)
        #expect(["space old", "space new", "loft"].map { known.last([String].self, $0, h) != nil } == [false, true, true])
    }

    @Test func aHeldAnswerIsOnlyForTheQuestionOnScreen() throws {
        let known = Known(name: "test-" + UUID().uuidString), h = try host("a"), q = try question("q", seen: "f")
        defer { try? FileManager.default.removeItem(at: known.root) }
        let held = Held(host: h.id, q: q, answer: "Database")
        known.held = [held]
        #expect(known.held == [held])
        #expect(held.id == Store.Asked(host: h, q: q).id)
        #expect(held.now([try question("other", seen: "f"), q]) == .same)
        #expect(held.now([try question("q", seen: "g")]) == .changed)
        #expect(held.now([]) == .closed)
    }

    @Test func aTailnetAddress() {
        func ip(_ a: UInt32, _ b: UInt32) -> UInt32 { a << 24 | b << 16 | 0x0101 }
        #expect(Tailscale.tailnet(ip(100, 64)) && Tailscale.tailnet(ip(100, 127)))
        #expect(!Tailscale.tailnet(ip(100, 63)) && !Tailscale.tailnet(ip(100, 128)) && !Tailscale.tailnet(ip(10, 64)))
    }
}
