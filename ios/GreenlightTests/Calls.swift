import AVFoundation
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

    @Test func aHandOffWhileMutedTakesNothingSaidAfter() async throws {
        let c = try call("openai")
        c.mute(true)
        c.on(.delegated("a"))
        c.mute(false)
        c.on(.heard("Merge"))
        try await Task.sleep(for: .milliseconds(100))
        #expect(c.asked == nil)
        c.on(.heard(" search"))
        c.on(.delegated("b"))
        try await settle { c.asked != nil }
        #expect(c.asked?.words == "Merge search")
    }

    /// Gemini closes the call Chief is working on while you're already saying something else.
    @Test func aCancelledCallKeepsYourNextWords() async throws {
        let c = try call("gemini")
        c.on(.heard("Look at search"))
        c.on(.asked("a", ""))
        try await settle { c.asked?.n == 1 }
        c.on(.heard("And receipts"))
        c.on(.cancelled("a"))
        #expect(c.heard == "And receipts")
        c.on(.asked("b", ""))
        try await settle { c.asked?.n == 2 }
        #expect(c.asked?.words == "And receipts")
        c.on(.heard("Half a"))
        c.on(.asked("c", ""))
        c.on(.cancelled("c"))
        #expect(c.heard.isEmpty, "the words of a call it closed before they went aren't the next one's")
    }

    /// Gemini says its connection ends soon while Chief works: the answer is read before it moves to the next one.
    @Test func itMovesOnlyOnceTheAnswerWasRead() async throws {
        let c = try call("gemini"), moved = { c.resumed != .distantPast }
        c.on(.resumable("old"))
        c.on(.heard("Look at search"))
        c.on(.asked("a", ""))
        try await settle { c.asked != nil }
        c.on(.goAway)
        #expect(!moved(), "Chief is still on it")
        c.answer("Search is in review.")
        c.on(.resumable("from before it was read"))
        #expect(!moved(), "the answer isn't read yet")
        c.on(.audio(Data(repeating: 0x20, count: 4800)))
        #expect(c.phase == .speaking && !moved())
        c.on(.turnDone)
        #expect(!moved(), "the newest handle is from before the answer")
        c.on(.heard("And"))
        c.on(.resumable("new"))
        #expect(!moved(), "you're talking")
        c.on(.heard(" receipts"))
        c.on(.asked("b", ""))
        try await settle { c.asked?.n == 2 }
        c.answer("")  // nothing to read
        #expect(moved())
        #expect(c.phase == .listening)
    }

    /// Gemini's connection drops in the middle of a sentence, and again before Chief got a whole one.
    @Test func aDroppedConnectionKeepsWhatYouSaid() async throws {
        let c = try call("gemini")
        c.on(.heard("Don't merge search until"))
        c.resume()
        c.on(.heard(" CI passes"))  // Gemini's words come with their space (geminiEvents)
        c.on(.asked("a", ""))
        c.resume()
        try await Task.sleep(for: .milliseconds(100))
        #expect(c.asked == nil && !c.heard.isEmpty, "that hand-off went with the connection, not the words")
        c.on(.asked("b", ""))
        try await settle { c.asked != nil }
        #expect(c.asked == Call.Request(n: 1, words: "Don't merge search until CI passes"))
    }

    @Test(arguments: ["openai", "gemini"]) func stopSilencesItUntilYouAskAgain(_ kind: String) async throws {
        let c = try call(kind), loud = LiveEvent.audio(Data(repeating: 0x20, count: 4800))
        let ask = { (id: String) in c.on(kind == "openai" ? .delegated(id) : .asked(id, "")) }
        c.on(.heard("Look at search"))
        ask("a")
        try await settle { c.asked?.n == 1 }
        c.answer("Search is in review.")
        c.on(loud)
        c.on(.heard("Stop"))
        ask("b")
        try await settle { c.asked?.n == 2 }
        c.hush()
        c.on(loud)
        #expect(c.phase == .listening, "the rest of it isn't played")
        c.on(.heard("Go on"))
        ask("c")
        try await settle { c.asked?.n == 3 }
        c.answer("Receipts stopped.")
        c.on(loud)
        #expect(c.phase == .speaking)
        c.on(.interrupted)
        #expect(c.phase == .listening, "you cut in")
    }

    /// Two hand-offs for the same words, both before the words: the first takes them, and the second doesn't take your next ones.
    @Test func aSecondHandOffLeavesYourNextWords() async throws {
        let c = try call("gemini")
        c.on(.asked("a", ""))
        c.on(.asked("b", ""))
        c.on(.heard("Look at search"))
        try await settle { c.asked != nil }
        c.on(.heard("And rec"))
        try await Task.sleep(for: .milliseconds(100))
        #expect(c.asked == Call.Request(n: 1, words: "Look at search") && c.heard == "And rec")
    }

    /// What you asked before it failed, and you've asked for something else since: that still gets its answer under its own call.
    @Test func anOlderFailureLeavesTheNewestCallOpen() async throws {
        let c = try call("gemini"), moved = { c.resumed != .distantPast }
        for (n, id) in ["a", "b"].enumerated() {
            c.on(.heard(" Look at \(id)"))
            c.on(.asked(id, ""))
            try await settle { c.asked?.n == n + 1 }
        }
        c.answer("Couldn't reach studio.", last: false)
        #expect(c.phase == .thinking, "it's still waiting for the second one's")
        c.on(.goAway)
        c.on(.resumable("while b is open"))
        #expect(!moved())
        c.answer("")
        c.on(.resumable("after it"))
        #expect(c.phase == .listening && moved())
        c.hush()
        c.answer("Too late.", last: false)
        #expect(c.phase == .listening, "a failure after a stop leaves nothing to wait for")
    }

    /// It's quiet once the last of what it was sent has played, not an earlier part or what you cut off.
    @Test func theSpeakerIsDoneOnceTheLastOfItPlayed() {
        let s = Sound(), some = Data(repeating: 0x20, count: 4800)
        var done = 0
        s.done = { done += 1 }
        s.play(some)
        let first = s.turn
        s.play(some)
        s.played(first)
        #expect(done == 0, "more came")
        s.played(s.turn)
        #expect(done == 1)
        let cut = s.turn
        s.hush()
        s.played(cut)
        #expect(done == 1, "that was cut off")
    }

    @Test func aHeadsetChangeStartsTheSoundAgainAndALostMicrophoneEndsTheCall() async throws {
        let s = Sound(), n = NotificationCenter.default
        var (starts, done, gone) = (0, 0, [String]())
        (s.done, s.gone) = ({ done += 1 }, { gone.append($0) })
        s.restart = { starts += 1 }
        s.watch()
        n.post(name: .AVAudioEngineConfigurationChange, object: s.engine)
        #expect((starts, done) == (1, 1) && gone.isEmpty)
        s.restart = { throw Sound.NoMic() }
        n.post(name: .AVAudioEngineConfigurationChange, object: s.engine)
        #expect(gone.count == 1 && gone.last?.contains("went away") == true)
        n.post(name: AVAudioSession.didBecomeInactiveNotification, object: AVAudioSession.sharedInstance())
        #expect(gone.count == 2 && gone.last?.contains("took the microphone") == true)
        n.post(name: AVAudioSession.mediaServicesWereResetNotification, object: AVAudioSession.sharedInstance())
        #expect(gone.count == 3 && gone.last?.contains("restarted") == true)
        s.stop()
        n.post(name: .AVAudioEngineConfigurationChange, object: s.engine)
        n.post(name: AVAudioSession.didBecomeInactiveNotification, object: AVAudioSession.sharedInstance())
        #expect((starts, done, gone.count) == (1, 2, 3), "nothing after the call")
    }

    @Test func aSoundThatNeverStartedLeavesOtherAppsTheirs() {
        let s = Sound()
        var left = 0
        s.letGo = { left += 1 }
        s.stop()
        #expect(left == 0, "the call ended while iOS asked for the microphone")
        s.restart = {}
        s.stop()
        s.stop()
        #expect(left == 1)
    }

    @Test func aForgottenCallEnds() async throws {
        let c = try call("openai")
        c.idle = 0.3
        c.wait()
        let watching = Task { await c.watch() }
        try await Task.sleep(for: .milliseconds(600))
        #expect(c.phase == .thinking, "not while Chief works")
        c.answer("")
        await watching.value
        guard case .ended(let why) = c.phase else { Issue.record("still on"); return }
        #expect(why?.contains("nobody had said anything") == true)
    }

    /// The microphone's sound as each voice wants it: a second stays a second, at the same pitch.
    @Test(arguments: [24000.0, 16000.0]) func theMicrophoneIsConverted(_ rate: Double) throws {
        let from = try #require(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
        let to = try #require(AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true))
        let c = try #require(AVAudioConverter(from: from, to: to))
        var out: [Int16] = []
        for n in 0..<25 {
            let b = try #require(AVAudioPCMBuffer(pcmFormat: from, frameCapacity: 1920))
            b.frameLength = 1920
            for i in 0..<1920 { b.floatChannelData![0][i] = 0.5 * Float(sin(2 * .pi * 440 * Double(n * 1920 + i) / 48000)) }
            guard let got = Sound.convert(b, c, to) else { continue }
            out += UnsafeBufferPointer(start: got.int16ChannelData![0], count: Int(got.frameLength))
        }
        #expect(abs(Double(out.count) - rate) < rate / 50)
        let crossings = zip(out, out.dropFirst()).filter { $0 < 0 && $1 >= 0 }.count
        #expect((430...445).contains(crossings), "\(crossings) waves of a 440 Hz tone")
        #expect(out.max().map { (15000...18000).contains($0) } == true)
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
        #expect(Call.speakable("**Sign-in** waits:\n\n- Search is in [review](https://example.com)\n- Run `make`, *maybe* 2 * 3 times\n\n```\nrm x\n```\nOK?")
            == "Sign-in waits: Search is in review. Run make, maybe 2 * 3 times. OK?")
    }

    @Test func aProviderThisAppDoesNotKnowIsNoCall() { #expect(Call(kind: "other", at: URL(string: "https://a.example.com/v1/live")!, token: "t") == nil) }

    @Test func switchingTabsStaysConnectedAndTellsVoiceService() async throws {
        // OpenAI: sends session.instructions.append with tab switch note and invalidates delayed pre-switch hand-off
        let oa = try call("openai")
        oa.on(.started)
        oa.on(.heard("First tab question"))
        oa.on(.delegated("d1"))
        try await Task.sleep(for: .milliseconds(50))
        #expect(oa.phase == .thinking)
        oa.switchTab(to: "Deploy")
        #expect(oa.phase == .listening, "call stays connected on tab switch")
        #expect(oa.heard.isEmpty)

        // Delayed pre-switch OpenAI delegation must NOT consume words spoken in the newly selected tab
        let prevAsked = oa.asked
        oa.on(.delegated("d-stale"))
        oa.switchTab(to: "Release")
        oa.on(.heard("Words in new tab"))
        try await Task.sleep(for: .milliseconds(50))
        #expect(oa.asked == prevAsked, "stale pre-switch delegation must not consume new-tab speech")
        #expect(oa.heard == "Words in new tab")

        // Gemini: closes open call and sends silent clientContent without hanging up
        let gem = try call("gemini")
        gem.on(.started)
        gem.on(.heard("First tab question"))
        gem.on(.asked("g1", "First tab question"))
        try await Task.sleep(for: .milliseconds(50))
        #expect(gem.phase == .thinking)
        gem.switchTab(to: "Deploy")
        #expect(gem.phase == .listening, "gemini call stays connected on tab switch")
        #expect(gem.heard.isEmpty)
    }
}
