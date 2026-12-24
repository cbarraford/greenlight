import Foundation
import Testing
@testable import Live

/// Live Chat's hand-offs: which of your words go to Chief, and when the call is over. No socket opens here.
@MainActor @Suite struct Calls {
    private func call(_ kind: String) throws -> Call {
        let c = try #require(Call(kind: kind, at: URL(string: "https://studio.example.com/v1/live")!, token: "t", silent: true))
        c.handOffDelay = 0.01
        c.on(.started)
        return c
    }

    private func settle(_ so: () -> Bool) async throws { for _ in 0..<200 where !so() { try await Task.sleep(for: .milliseconds(10)) } }

    @Test(arguments: ["openai", "gemini"]) func yourWordsGoToChiefOnce(_ kind: String) async throws {
        let c = try call(kind)
        #expect(c.phase == .listening)
        c.on(.heard(" What's"))
        c.on(kind == "openai" ? .delegated("a") : .asked("a", "what the voice made of it"))
        c.on(.heard(" holding up receipts?"))  // the end of it can come after the hand-off
        try await settle { c.asked != nil }
        #expect(c.asked?.words == "What's holding up receipts?")
        #expect(c.phase == .thinking && c.heard.isEmpty)
        c.on(kind == "openai" ? .delegated("b") : .asked("b", "again"))
        try await Task.sleep(for: .milliseconds(100))
        #expect(c.asked?.n == 1, "a second hand-off for the same words asks nothing")
        c.answer("A failing print test.")
        #expect(c.phase == .listening)
    }

    @Test func nothingSaidBeforeAMuteIsSent() async throws {
        let c = try call("openai")
        c.on(.heard("Merge it"))
        c.on(.delegated("a"))
        c.mute(true)
        c.mute(false)
        try await Task.sleep(for: .milliseconds(100))
        #expect(c.asked == nil)
    }

    @Test func itSpeaksUntilASilence() throws {
        let c = try call("openai")
        c.on(.audio(Data(repeating: 0x20, count: 4800)))
        #expect(c.phase == .speaking)
        c.on(.audio(Data(count: 48000)))
        #expect(c.phase == .listening)
    }

    @Test func aRefusalEndsItWithTheReason() throws {
        let c = try call("openai")
        c.on(.closed("hung up"))
        guard case .ended(let why) = c.phase else { Issue.record("still on"); return }
        #expect(why?.contains("hung up") == true)
        c.end()
        #expect(c.phase == .ended(why), "the first reason stays")
    }

    @Test func markdownIsReadAsWords() {
        #expect(Call.speakable("**Sign-in** waits:\n\n- Search is in [review](https://example.com)\n- Run `make`\n\n```\nrm x\n```\nOK?")
            == "Sign-in waits: Search is in review. Run make. OK?")
    }

    @Test func aProviderThisAppDoesNotKnowIsNoCall() { #expect(Call(kind: "other", at: URL(string: "https://a.example.com/v1/live")!, token: "t") == nil) }
}
