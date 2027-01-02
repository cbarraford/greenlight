import AVFoundation
import Foundation
import Observation

// Live Chat's conversation: the voice provider listens, takes the turns and reads Chief's answers aloud; Chief does the thinking.
// It's the Mac app's voice mode (Voice, in app/Sources/SpeechTurnEngine.swift) without its stage, on the same socket code (LiveVoice).
// Swift 5 in a module of its own, because the files it shares with the Mac app are.

/// What the Mac app keeps in its settings and helpers, for the files shared with it.
extension String { var nilIfEmpty: String? { isEmpty ? nil : self } }
extension LiveAPI { var voice: String { defaultVoice } }

@MainActor @Observable public final class Call {
    public enum Phase: Equatable, Sendable { case connecting, listening, thinking, speaking, ended(String?) }
    /// One thing you asked for. Every one is new, even in the same words.
    public struct Request: Equatable, Sendable { public let n: Int, words: String }

    public private(set) var heard = ""  // what you're saying now
    public private(set) var asked: Request?  // the last thing you asked for: whoever watches it sends it to Chief, then calls `answer`
    public private(set) var muted = false
    public let provider: String
    public var phase: Phase { over ?? (!up ? .connecting : speaking ? .speaking : waiting ? .thinking : .listening) }

    @ObservationIgnored private let live = LiveVoice()
    @ObservationIgnored private let sound: Sound?
    private var over: Phase?
    private var up = false
    private var speaking = false
    private var waiting = false
    @ObservationIgnored private var open = Set<String>()  // Gemini's calls: each needs an answer or an end
    @ObservationIgnored private var current: String?      // the hand-off the next answer is read under
    @ObservationIgnored private var lastDelegation: String?  // kept across tab switches so consecutive GPT-Live tab switches can still send notices without allowing stale playback
    @ObservationIgnored private var takes = 0
    @ObservationIgnored private var mutes = 0
    @ObservationIgnored private var switches = 0
    @ObservationIgnored private var quiet = 0.0  // seconds of silence so far
    @ObservationIgnored private var moving = false
    @ObservationIgnored private var unread = false  // an answer it hasn't begun to read
    @ObservationIgnored private var fresh = false   // it gave a handle to go on from since the last answer
    @ObservationIgnored private var hushing = false  // you said stop: the rest of what it's saying isn't played
    @ObservationIgnored private(set) var resumed = Date.distantPast
    @ObservationIgnored var handOffDelay = 0.1  // your last words can come a little after the hand-off
    @ObservationIgnored var idle = 300.0  // seconds with nothing said before a call is taken for a forgotten one
    @ObservationIgnored private var stirred = Date()

    /// nil when this app doesn't speak that provider's protocol. `at` is the host's /v1/live, `token` this phone's own; the provider's
    /// key stays on the host. `silent`: no microphone or speaker, for tests.
    public init?(kind: String, at url: URL, token: String, silent: Bool = false) {
        guard var api = LiveAPI.of(kind == "openai" ? "live" : kind), let host = url.host() else { return nil }
        let tls = url.scheme == "https", port = url.port ?? (tls ? 443 : 80)
        (api.host, api.path, api.keyHeader) = (url.port == nil ? host : "\(host):\(port)", url.path(), "Authorization: Bearer ")
        live.api = api
        live.endpoint = (host, UInt16(clamping: port), tls)
        live.relayed = true
        provider = api.name
        sound = silent ? nil : Sound()
        self.token = token
    }
    @ObservationIgnored private let token: String

    public func start() async {
        guard over == nil else { return }
        if let sound {
            guard await AVAudioApplication.requestRecordPermission() else { return end("Greenlight can't use the microphone. Allow it in Settings › Apps › Greenlight.") }
            guard over == nil else { return }  // closed while iOS asked
            let live = live
            sound.gone = { [weak self] why in self?.end(why) }
            sound.done = { [weak self] in self?.hushed() }
            do { try sound.start(as: live.fmt) { live.mic($0) } } catch { return end("The microphone or speaker didn't start: \(error.localizedDescription)") }
        }
        live.open(token) { [weak self] e in MainActor.assumeIsolated { self?.on(e) } }  // LiveVoice calls back on the main queue
        Task { await watch() }
    }

    /// Ends a forgotten call, which costs money. The host can't tell: the microphone's silence is sent too, even muted.
    func watch() async {
        stirred = .now
        while over == nil {
            if speaking || waiting { stirred = .now }
            let left = idle + stirred.timeIntervalSinceNow
            guard left > 0 else { return end("Live Chat ended: nobody had said anything for a while.") }
            try? await Task.sleep(for: .seconds(min(left, 5)))
        }
    }

    public func end(_ why: String? = nil) {
        guard over == nil else { return }
        over = .ended(why)
        live.close()
        sound?.stop()
        (open, current, lastDelegation, waiting, speaking) = ([], nil, nil, false, false)
    }

    public func mute(_ on: Bool) {
        muted = on
        live.mute(on)
        mutes += 1
        if on { heard = "" }
    }

    /// Chief's answer to the last request, read aloud. With no hand-off open (after a tapped or typed one, unless GPT-Live has one from before) it's on the screen only.
    /// Not `last`: something you asked for since still needs its own answer under the open hand-off.
    /// ponytail: the whole reply at once, when it's done: sentence by sentence starts sooner, and needs the Mac's queue of cues
    public func answer(_ text: String, last: Bool = true) {
        if last { waiting = false }
        guard over == nil, let id = current else { return }
        guard !text.isEmpty else { return last ? finish(id) : () }
        let words = Call.speakable(text).nilIfEmpty ?? "It's on your screen."  // only code
        live.send(live.api.read(id, words, last))
        if last, live.api.holdsCalls { open.remove(id); (current, unread, fresh) = (nil, true, false) }
    }

    /// You said stop: it goes quiet, and nothing more is read out until you ask for something else.
    public func hush() {
        (waiting, hushing) = (false, true)
        if let id = current { finish(id) }
        current = nil
        sound?.hush()
        hushed()
    }

    /// Switched to another Chief chat tab without hanging up: stop speaking the old tab's answer, close any open calls
    /// from the old tab, and notify the voice service so conversations don't mix.
    public func switchTab(to title: String) {
        guard over == nil else { return }
        switches += 1
        let prev = current ?? lastDelegation
        hush()
        for id in Array(open) { finish(id) }
        heard = ""
        unread = false
        if let note = live.api.switchTab(prev, title) {
            live.send(note)
        }
    }

    /// Chief is at work on something you tapped or typed, not said.
    public func wait() { waiting = true }

    // ---- what the provider says

    func on(_ e: LiveEvent) {
        guard over == nil else { return }
        switch e {
        case .started: up = true
        case .heard(let d): if !muted { stirred = .now; heard = heard.isEmpty ? String(d.drop(while: \.isWhitespace)) : heard + d }
        case .audio(let d): play(d)
        case .delegated(let id): handOff(id)
        case .asked(let id, _): open.insert(id); handOff(id)  // Gemini's own words for it can echo what it read out: only yours go to Chief
        case .cancelled(let id):
            if open.remove(id) != nil, current != id, open.allSatisfy({ $0 == current }) { heard = "" }  // Chief has the current one's words already
            if current == id { current = nil }
            moveIfIdle()
        case .interrupted: unread = false; sound?.hush(); hushed()
        case .turnDone: hushing = false; if let sound, speaking { sound.mark() } else { hushed() }  // it's quiet once what it sent has played
        case .goAway: moving = true; moveIfIdle()
        case .failed(_, let m): if !up { end("\(provider) refused the session: \(m)") }
        case .closed(let why):
            if live.resumable, Date().timeIntervalSince(resumed) > 60 { return resume() }  // twice in a minute isn't a blip
            end("\(provider) \(why)")
        case .resumable: if open.isEmpty, !unread { fresh = true; moveIfIdle() }
        case .said, .other: break
        }
    }

    private func handOff(_ id: String) {
        let (m, t, sw) = (mutes, takes, switches)  // as it is now, not once the task runs
        Task { await handOff(id, m, t, sw) }
    }

    private func handOff(_ id: String, _ m: Int, _ t: Int, _ sw: Int) async {
        let holds = live.api.holdsCalls
        for _ in 0..<3 {
            try? await Task.sleep(for: .seconds(handOffDelay))
            if !heard.isEmpty || takes != t || switches != sw { break }
        }
        guard over == nil, !holds || open.contains(id) else { return }
        let words = heard.trimmingCharacters(in: .whitespacesAndNewlines)
        // said before or during a mute/tab switch, a second call for words the first one took, or nothing: nobody will answer it
        guard !muted, m == mutes, takes == t, sw == switches, !words.isEmpty else { return finish(id) }
        if holds, let old = current { finish(old) }  // you asked for something else: the old answer goes unread
        if !holds { lastDelegation = id }
        (heard, takes, current, waiting, hushing) = ("", takes + 1, id, true, false)
        asked = Request(n: takes, words: words)
    }

    /// A hand-off nothing more will answer: Gemini's must be closed, with nothing said.
    private func finish(_ id: String) {
        if open.remove(id) != nil, let done = live.api.done { live.send(done(id)) }
        if current == id, live.api.holdsCalls { current = nil }
        moveIfIdle()
    }

    /// GPT-Live streams all the time, silence between turns; Gemini only while it speaks, and then says its turn is over.
    private func play(_ d: Data) {
        unread = false
        guard !hushing else { return }
        let loud = audible(d)
        quiet = loud ? 0 : quiet + Double(d.count) / 48000
        guard speaking || loud else { return }
        speaking = true
        sound?.play(d)
        if quiet > 0.8, !live.api.holdsCalls { hushed() }
    }

    private func hushed() { speaking = false; moveIfIdle() }

    /// Gemini's connections last about ten minutes, and it says when one is about to end. The next goes on from the newest handle, so it
    /// waits for one from after the last answer, while nothing is being said or answered. When that doesn't come, Gemini's own close moves it.
    private func moveIfIdle() { if moving, fresh, !unread, !speaking, heard.isEmpty, open.isEmpty { resume() } }
    /// What you've said so far stays: the rest of a sentence the connection dropped in could mean the opposite without it.
    func resume() {
        (moving, unread, fresh, resumed, open, current, lastDelegation, speaking) = (false, false, false, Date(), [], nil, nil, false)
        live.resume()
    }

    /// Chief's Markdown as words to say: no marks, links by their name, code left on the screen.
    nonisolated static func speakable(_ md: String) -> String {
        var out: [String] = [], code = false
        for raw in md.components(separatedBy: "\n") {
            var l = raw.trimmingCharacters(in: .whitespaces)
            if l.hasPrefix("```") { code.toggle(); continue }
            if code || l.isEmpty { continue }
            l = l.replacingOccurrences(of: #"^(#{1,6}|[-*•]|\d{1,3}[.)])\s+"#, with: "", options: .regularExpression)
            l = l.replacingOccurrences(of: #"\[([^\]]*)\]\([^)]*\)"#, with: "$1", options: .regularExpression)
            l = l.replacingOccurrences(of: #"\*\*|__|`"#, with: "", options: .regularExpression)
            l = l.replacingOccurrences(of: #"(?<![\w*])\*(\S|\S[^*]*\S)\*(?![\w*])"#, with: "$1", options: .regularExpression)
            if let c = l.last, !".!?:;,…".contains(c) { l += "." }  // a list is read as sentences
            out.append(l)
        }
        return out.joined(separator: " ")
    }
}

/// The microphone and the speaker, with the voice's own echo taken out. Used from the main thread; the mic comes on an audio thread.
final class Sound {
    let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    private let fmt = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!  // both voices speak it
    private var watching: [NSObjectProtocol] = []
    var restart: (() throws -> Void)?  // there while it runs
    var gone: ((String) -> Void)?, done: (() -> Void)?
    private(set) var turn = 0
    var letGo = { _ = try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation) }

    struct NoMic: LocalizedError { let errorDescription: String? = "there's no microphone" }

    func start(as to: AVAudioFormat, _ mic: @escaping (AVAudioPCMBuffer) -> Void) throws {
        let s = AVAudioSession.sharedInstance()
        try s.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetoothHFP])
        try s.setActive(true)
        try? engine.inputNode.setVoiceProcessingEnabled(true)  // takes the voice out of what the mic hears; the simulator may have none
        engine.attach(player)
        restart = { [unowned self] in
            engine.inputNode.removeTap(onBus: 0)
            try engine.connectNode(player, to: engine.mainMixerNode, format: fmt)
            let from = engine.inputNode.outputFormat(forBus: 0)
            guard from.sampleRate > 0, from.channelCount > 0, let c = AVAudioConverter(from: from, to: to) else { throw NoMic() }
            if from.channelCount > 1 { c.channelMap = [0] }
            try engine.inputNode.installAudioTap(onBus: 0, bufferSize: AVAudioFrameCount(from.sampleRate / 25), format: from) { b, _ in
                if let out = Sound.convert(AVAudioPCMBuffer(copying: b), c, to) { mic(out) }
            }
            engine.prepare()
            try engine.start()
            try player.playAudio()
        }
        try restart?()
        watch()
    }

    /// What can happen to the phone's sound during a call.
    func watch() {
        let n = NotificationCenter.default, s = AVAudioSession.sharedInstance()
        // headphones came or went: the engine has stopped, and may have another format now
        watching.append(n.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
            guard let self, self.restart != nil else { return }
            self.hush()  // what was queued went with the old one
            self.done?()
            do { try self.restart?() } catch { self.gone?("The microphone or speaker went away.") }
        })
        watching.append(n.addObserver(forName: AVAudioSession.didBecomeInactiveNotification, object: s, queue: .main) { [weak self] _ in
            self?.gone?("Another call or app took the microphone.")
        })
        watching.append(n.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: s, queue: .main) { [weak self] _ in
            self?.gone?("The phone's sound restarted. Start Live Chat again.")
        })
    }

    static func convert(_ b: AVAudioPCMBuffer, _ c: AVAudioConverter, _ to: AVAudioFormat) -> AVAudioPCMBuffer? {
        guard let out = AVAudioPCMBuffer(pcmFormat: to, frameCapacity: AVAudioFrameCount(Double(b.frameLength) * to.sampleRate / b.format.sampleRate) + 32) else { return nil }
        var fed = false, err: NSError?
        c.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData
            return b
        }
        return err == nil && out.frameLength > 0 ? out : nil
    }

    func play(_ d: Data) {
        turn += 1
        guard engine.isRunning, let b = floatBuf24k(d, format: fmt) else { return }
        player.scheduleBuffer(b)
        if !player.isPlaying { try? player.playAudio() }
    }

    /// Calls `done` once everything sent so far has played, unless more came meanwhile.
    func mark() {
        let n = turn, b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 1)!
        b.frameLength = 1
        guard engine.isRunning, player.isPlaying else { done?(); return }
        player.scheduleBuffer(b, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            DispatchQueue.main.async { self?.played(n) }
        }
    }
    func played(_ n: Int) { if turn == n { done?() } }

    /// You cut in: what's queued isn't played.
    func hush() { turn += 1; player.stop(); if engine.isRunning { try? player.playAudio() } }

    func stop() {
        guard restart != nil else { return }  // it never started: the sound may be another app's
        restart = nil
        watching.forEach(NotificationCenter.default.removeObserver)
        watching = []
        engine.inputNode.removeTap(onBus: 0)
        player.stop(); engine.stop()
        letGo()
    }
}
