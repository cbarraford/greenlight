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
        #expect(try known.root.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true)
        try FileManager.default.removeItem(at: known.root)  // as when a push started the app before the first unlock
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
        #expect(try URL(filePath: known.root.path).resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true, "made again, it's still in no backup")
        var (root, yes) = (URL(filePath: known.root.path), URLResourceValues())
        yes.isExcludedFromBackup = false
        try root.setResourceValues(yes)
        known.keep(["x"], "loft", h)
        #expect(try URL(filePath: known.root.path).resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true)
    }

    @Test func oldWorkspacesGoAndTheRestStays() throws {
        let known = Known(name: "test-" + UUID().uuidString), h = try host("a")
        defer { try? FileManager.default.removeItem(at: known.root) }
        for name in ["space old", "space new", "loft"] { known.keep(["x"], name, h) }
        for name in ["space%20old", "loft"] { try FileManager.default.setAttributes([.modificationDate: Date.now - 8 * 86400], ofItemAtPath: known.root.appending(path: "host%20a").path + "/" + name) }
        known.prune(h)
        #expect(["space old", "space new", "loft"].map { known.last([String].self, $0, h) != nil } == [false, true, true])
    }

    @Test func aHeldAnswerIsOnlyForTheQuestionOnScreen() throws {
        let known = Known(name: "test-" + UUID().uuidString), h = try host("a"), q = try question("q", seen: "f")
        defer { try? FileManager.default.removeItem(at: known.root) }
        let held = Held(host: h.id, q: q, answer: "Database")
        known.hold([held], was: [])
        #expect(known.held == [held])
        #expect(held.id == Store.Asked(host: h, q: q).id)
        #expect(held.now([try question("other", seen: "f"), q]) == .same)
        #expect(held.now([try question("q", seen: "g")]) == .changed)
        #expect(held.now([]) == .closed)
    }

    @Test func anAnswerTakenBackStaysBackWhenThatCantBeSaved() throws {
        let known = Known(name: "test-" + UUID().uuidString), file = known.root.appending(path: "held"), h = try host("a")
        defer { try? FileManager.default.removeItem(at: known.root) }
        let one = Held(host: h.id, q: try question("q", seen: "f"), answer: "Database"), two = Held(host: h.id, q: try question("r", seen: "f"), answer: "Memory")
        try FileManager.default.createDirectory(at: file.appending(path: "in the way"), withIntermediateDirectories: true)  // nothing can be written over it
        known.hold([one, two], was: [one])
        #expect(FileManager.default.fileExists(atPath: file.path), "what was saved before stays")
        known.hold([two], was: [one, two])
        #expect(!FileManager.default.fileExists(atPath: file.path), "it can't be sent after a restart")
    }

    @Test func aHostGetsTenSecondsUnlessATestSaysOtherwise() {
        #expect(API.limit(["Greenlight"]) == 10 && API.limit(["Greenlight", "-timeout"]) == 10 && API.limit(["Greenlight", "-timeout", "60"]) == 60)
        #expect(API.usual == 10)
    }

    @Test func aPageIsOldAfterAMinute() {
        let now = Date.now
        #expect(!isOld(now - 59, now: now) && isOld(now - 60, now: now))
    }

    /// The "isn't sent yet" notification is up for as long as its answer waits, whatever else is known of its question.
    @Test func aWaitingAnswersNotification() throws {
        let about = Alerts.About(["host": "a", "question": "q"]), id = Alerts.waitingID("a", "q")
        func gone(_ identifier: String, open: [Question] = [], closed: Set<String> = [], held: Set<String> = []) -> Bool {
            Alerts.left(about, in: identifier, open: ["a": open], closed: ["a": closed], paired: ["a"], held: held).isEmpty
        }
        #expect(!gone(id, held: [id]) && !gone(id, closed: ["q"], held: [id]), "opening the app says why it wasn't sent")
        let open = [try question("q", seen: "f")]
        #expect(gone(id, open: open), "taken back, with the question still open")
        #expect(gone("push") && !gone("push", open: open, held: [id]))
    }

    @Test func aTerminalsWordsAreNotStored() throws {
        let page = try JSONDecoder().decode(SpacePage.self, from: Data(#"""
        {"name":"fix","title":"Fix","ref":"","url":"","state":"needs","goal_text":"","stages":[],"stage":null,"at":"","do":"","by":"","said":"Its last message",
         "ask":{"seen":"s","question":"Run rm -rf build?","typed_held":null,"options":[{"key":"1","label":"Yes","does":"","held":null}]},
         "agent":{"state":"waiting","type":"claude","since":null},"terminal":true}
        """#.utf8))
        #expect(page.ask != nil && page.kept.ask == nil && page.kept.said == "Its last message")
    }

    @Test func aTailnetAddress() {
        func ip(_ a: UInt32, _ b: UInt32) -> UInt32 { a << 24 | b << 16 | 0x0101 }
        #expect(Tailscale.tailnet(ip(100, 64)) && Tailscale.tailnet(ip(100, 127)))
        #expect(!Tailscale.tailnet(ip(100, 63)) && !Tailscale.tailnet(ip(100, 128)) && !Tailscale.tailnet(ip(10, 64)))
    }

    @Test func uncertainChoicePromotesOnlyWhenDeliveryWasUncertainAndPromptMoved() {
        // Uncertain choice reply whose prompt cleared on a superseding poll promotes to "probably arrived".
        var d = Draft()
        d.recordFailure(Message(seen: "s1", key: "2", text: nil), error: .unreachable, hostName: "studio")
        d.resolveIfPromptMoved(askSeen: "s1")  // same prompt: stays unsure
        #expect(d.unsure != nil && d.mayHaveArrived && d.note?.contains("probably arrived") != true)
        d.resolveIfPromptMoved(askSeen: nil)   // prompt cleared: promoted
        #expect(d.unsure == nil && !d.mayHaveArrived && d.note == "It isn't asking that any more, so your answer probably arrived.")

        // An explicit host refusal whose text happens to include "this may not have arrived" is NEVER promoted.
        var refused = Draft()
        refused.recordFailure(Message(seen: "s1", key: "2", text: nil), error: .refused("Refused: this may not have arrived"), hostName: "studio")
        refused.resolveIfPromptMoved(askSeen: "s2")
        #expect(refused.unsure != nil && !refused.mayHaveArrived && refused.note == "Refused: this may not have arrived")

        // Freeform typed messages are never auto-promoted as choice replies.
        var typed = Draft(words: "hello")
        typed.recordFailure(Message(seen: "s1", key: nil, text: "hello"), error: .notRunning, hostName: "studio")
        typed.resolveIfPromptMoved(askSeen: "s2")
        #expect(typed.unsure != nil && typed.mayHaveArrived)
    }
}
