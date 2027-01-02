import AppKit
import AVFoundation
import CoreAudio
import Foundation
import os
import Speech

/// Off-main-thread cadence throttle for mic and Chief speech waveform meters (~25 Hz, cuts ~46 Hz main-thread spam).
/// Kept strictly off `@MainActor` so the realtime `AVAudioEngine` tap never blocks or hops actors to decide whether to emit.
final class VoiceMeterThrottle: Sendable {
    private struct State: Sendable {
        var lastYou: TimeInterval = 0
        var lastChief: TimeInterval = 0
        var chiefZeroed = true
    }

    private let state = OSAllocatedUnfairLock(initialState: State())

    func shouldEmitYou(now: TimeInterval) -> Bool {
        state.withLock { s in
            guard now - s.lastYou >= 0.04 else { return false }
            s.lastYou = now
            return true
        }
    }

    func shouldEmitChief(now: TimeInterval, active: Bool) -> Bool {
        state.withLock { s in
            if !active && s.chiefZeroed { return false }
            guard now - s.lastChief >= 0.04 else { return false }
            s.lastChief = now
            if active { s.chiefZeroed = false }
            return true
        }
    }

    func markChiefZeroed() {
        state.withLock { $0.chiefZeroed = true }
    }
}

/// Lock-protected state shared between the main thread and the realtime `AVAudioEngine` input/mixer tap callbacks.
/// Kept strictly off `@MainActor` so realtime audio callbacks only acquire an unfair lock.
final class VoiceAudioTapState: @unchecked Sendable {
    private struct State {
        var request: SFSpeechAudioBufferRecognitionRequest?
        var micOff = false
        var voiceOut = false
    }

    private let state = OSAllocatedUnfairLock(uncheckedState: State())

    var request: SFSpeechAudioBufferRecognitionRequest? {
        get { state.withLockUnchecked { $0.request } }
        set { state.withLockUnchecked { $0.request = newValue } }
    }

    func setVoiceOut(_ active: Bool) {
        state.withLockUnchecked { $0.voiceOut = active }
    }

    func setMicOff(_ off: Bool, clearRequest: Bool) {
        state.withLockUnchecked { s in
            s.micOff = off
            if clearRequest { s.request = nil }
        }
    }

    func reset() {
        state.withLockUnchecked { s in
            s.request = nil
            s.micOff = false
        }
    }

    func snapshotInput() -> (request: SFSpeechAudioBufferRecognitionRequest?, micOff: Bool, voiceOut: Bool) {
        state.withLockUnchecked { ($0.request, $0.micOff, $0.voiceOut) }
    }

    func isVoiceOut() -> Bool {
        state.withLockUnchecked { $0.voiceOut }
    }
}

/// Tracks CoreAudio device pinning and private aggregate duplex device state for `Voice`.
struct VoiceAudioPinState {
    var duplex: AudioObjectID?  // pinDevices' aggregate, while the engine is on it
    var micTail = UInt32(0)  // on the aggregate, the mic's channels: the last of the engine's input
    var joined = false  // the unit is on one device pinDevices chose (the aggregate, or the mic that's also the output)
    var pinnedUIDs = ["", ""]
    var pinnedPicks: [AudioObjectID?] = [nil, nil]  // the picks at the last pin, and where each was

    static func connectedPicks() -> [AudioObjectID?] { [AudioPick.input.connected, AudioPick.output.connected] }

    mutating func notePins() {
        pinnedUIDs = [AudioPick.input.uid, AudioPick.output.uid]
        pinnedPicks = Self.connectedPicks()
    }

    /// A pick plugged in or out since the last pin, each side on its own. A pick changed in Settings isn't a reason to restart (any
    /// restart takes it), and doesn't hide the other side's.
    var picksMoved: Bool {
        let uids = [AudioPick.input.uid, AudioPick.output.uid], now = Self.connectedPicks()
        return (0..<2).contains { pinnedUIDs[$0] == uids[$0] && pinnedPicks[$0] != now[$0] }
    }

    mutating func dropDuplex() {
        if let duplex { AudioHardwareDestroyAggregateDevice(duplex) }
        duplex = nil; micTail = 0; joined = false
    }
}

/// Serializes `AVSpeechSynthesizer.write` one utterance at a time, converting each buffer to `format` and signalling
/// each line's end once on `didFinish`. On macOS 27.3.1 `write` never sends a 0-frame closing buffer (a 1-frame buffer
/// arrives instead) and concurrent `write` calls drop audio on all but one utterance; on older versions concurrent calls
/// can also interleave out of order.
final class AppleSpeech: NSObject, AVSpeechSynthesizerDelegate {
    private var synth: AVSpeechSynthesizer?
    private let format: AVAudioFormat
    private let voice: () -> AVSpeechSynthesisVoice?
    var onOut: (AVAudioPCMBuffer?, Bool, Int) -> Void
    private let epoch = OSAllocatedUnfairLock(initialState: 0)
    private var queue = [(text: String, gen: Int)]()
    private(set) var active: (utterance: AVSpeechUtterance, gen: Int)?

    var isIdle: Bool { active == nil && queue.isEmpty }

    /// `voice` is looked up when a line starts: listing the installed voices takes about 75 ms, and `stop()` runs for every engine.
    init(format: AVAudioFormat, voice: @autoclosure @escaping () -> AVSpeechSynthesisVoice?, onOut: @escaping (AVAudioPCMBuffer?, Bool, Int) -> Void) {
        self.format = format
        self.voice = voice
        self.onOut = onOut
        super.init()
    }

    deinit {
        epoch.withLock { $0 &+= 1 }
        synth?.delegate = nil
        synth?.stopSpeaking(at: .immediate)
    }

    func speak(_ text: String, gen: Int = 0) {
        queue.append((text, gen))
        if active == nil { startNext() }
    }

    func stop() {
        epoch.withLock { $0 &+= 1 }
        queue.removeAll()
        let wasActive = active != nil
        active = nil
        if wasActive, let old = synth {
            old.delegate = nil
            old.stopSpeaking(at: .immediate)
            synth = nil  // never reused: one stopped right after `write` can finish the next line with no audio (macOS 27.3.1)
        }
    }

    private func startNext() {
        guard active == nil, !queue.isEmpty else { return }
        let next = queue.removeFirst()
        let ep = epoch.withLock { $0 }
        let u = AVSpeechUtterance(string: next.text)
        u.voice = voice()
        active = (u, next.gen)
        let s = synth ?? {
            let created = AVSpeechSynthesizer()
            created.delegate = self
            synth = created
            return created
        }()
        let fmt = format
        let epLock = epoch
        var conv: AVAudioConverter?
        s.write(u) { [weak self] buf in
            guard self != nil, epLock.withLock({ $0 }) == ep, let b = buf as? AVAudioPCMBuffer, b.frameLength > 0 else { return }
            if conv?.inputFormat != b.format { conv = AVAudioConverter(from: b.format, to: fmt) }
            guard let out = conv.flatMap({ convert(b, $0, fmt) }) else { return }
            DispatchQueue.main.async { [weak self] in
                guard let self, epLock.withLock({ $0 }) == ep else { return }
                self.onOut(out, false, next.gen)
            }
        }
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        finish(utterance)
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        finish(utterance)
    }

    private func finish(_ utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { [weak self] in
            guard let self, let cur = self.active, cur.utterance === utterance else { return }
            self.active = nil
            self.onOut(nil, true, cur.gen)
            self.startNext()
        }
    }
}

extension Voice {
    /// The engine stopped itself (a headset in or out): start it again. If it won't, voice mode stops and says so, and the next start
    /// gets a new engine.
    func restart() {
        let left = isLive ? [] : lines.filter { $0 != waitWord }  // cut off by the change: said again, from the line that was playing
        silence()
        do { try startEngine(); listen(); left.forEach { say($0) } }  // listen() is a no-op on GPT-Live, whose socket stays up
        catch {
            liveLog.error("voice: audio restart failed: \(String(describing: error), privacy: .public)")
            core?.msgs.append(Msg(.note, "Voice mode stopped: the audio didn't restart after the devices changed (\(error.localizedDescription)). Start it again to pick it up."))
            stopAll()
            staleEngine = true
        }
    }

    /// Drops an engine whose start failed, voice processing and all, for a new one. The player moves to the new engine.
    /// Only while voice mode is off: play() checks `on` on the main thread and bails out first when it's off.
    func freshEngine() {
        engine.stop()
        if inputTapped { engine.inputNode.removeTap(onBus: 0); inputTapped = false }
        if mixerTapped { engine.mainMixerNode.removeTap(onBus: 0); mixerTapped = false }
        if vp { try? engine.inputNode.setVoiceProcessingEnabled(false); vp = false }
        player.stop()
        if engine.attachedNodes.contains(player) { engine.detach(player) }
        engine = AVAudioEngine(); pinned = false
        dropDuplex()  // after the engine's off it
    }

    /// Voice processing has one unit with a side for each (element 1 the mic, 0 the output), set after it's on (it builds the unit
    /// from the system's defaults). Without it the engine runs both on one unit and one device: the mic itself when it's also the
    /// output, else a private aggregate of the two.
    func pinDevices(_ input: AVAudioInputNode) {
        _ = AudioDevices.shared  // its listeners post defaultsChanged and listChanged, which keep the engine on the devices it should be on
        // A pin that doesn't land is logged and left until the next restart: a retry at each device change would loop, our own
        // aggregate coming and going being one
        notePins()
        if vp { input.pin(.input, element: 1); input.pin(.output, element: 0); dropDuplex(); return }  // an aggregate from a start without it
        guard let mic = AudioPick.input.connected ?? systemAudioDevice(.input), let out = AudioPick.output.connected ?? systemAudioDevice(.output) else { return }
        let old = audioPins.duplex, dev = mic == out ? mic : duplexDevice(mic, out)
        guard var id = dev else { return liveLog.error("voice: couldn't join the mic and the output") }
        let set = input.withUnit { u in u.map { AudioUnitSetProperty($0, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &id, UInt32(MemoryLayout<AudioDeviceID>.size)) } }
        guard set == noErr else {  // still on the old device: keep it, and drop the new aggregate
            if mic != out { AudioHardwareDestroyAggregateDevice(id) }
            return liveLog.error("voice: couldn't move to the mic and the output")
        }
        audioPins.duplex = mic == out ? nil : id; audioPins.joined = true
        audioPins.micTail = mic == out ? 0 : UInt32(audioChannels(mic, kAudioDevicePropertyScopeInput))  // the aggregate lists the output's inputs first
        if let old { AudioHardwareDestroyAggregateDevice(old) }
    }

    func notePins() { audioPins.notePins() }
    var picksMoved: Bool { audioPins.picksMoved }
    var joined: Bool { audioPins.joined }
    func dropDuplex() { audioPins.dropDuplex() }

    func startEngine() throws {
        engine.stop()
        let input = engine.inputNode
        vp = echoOn && (try? input.setVoiceProcessingEnabled(true)) != nil
        // Settings' mic and speakers, again on every restart (one that went away falls back to the default). With nothing picked now
        // or since this engine was made, nothing's touched: it runs on the system's defaults as before the picker existed.
        if !(AudioPick.input.uid + AudioPick.output.uid).isEmpty || pinned { pinDevices(input); pinned = true }
        let echoes = !vp  // ponytail: gates on headphones too; read the output's transport type if talking over GPT-Live while recording matters
        if !engine.attachedNodes.contains(player) { engine.attach(player) }
        try engine.link(player, to: engine.mainMixerNode, format: speechFormat)
        let inFormat = input.outputFormat(forBus: 0)  // after voice processing, which can change it
        guard inFormat.sampleRate > 0, inFormat.channelCount > 0 else {  // no input device: installTap would raise, not throw
            throw NSError(domain: "Voice", code: 1, userInfo: [NSLocalizedDescriptionKey: "No microphone is connected."])
        }
        engine.mainMixerNode.removeTap(onBus: 0)
        // AUVoiceProcessor (vpio) fails with -10875 ("client-side input and output formats do not match") when input and output
        // devices run at different sample rates (e.g. 48 kHz built-in mic + 44.1 kHz headphones) because mainMixerNode's
        // implicit connection to outputNode stays at the output device's rate. Match mixer->output to the input rate.
        if vp, let outFmt = matchedVoiceOutputFormat(inputRate: inFormat.sampleRate, outputFormat: engine.outputNode.inputFormat(forBus: 0)) {
            try engine.link(engine.mainMixerNode, to: engine.outputNode, format: outFmt)
        }
        let conv = isLive ? nil : AVAudioConverter(from: inFormat, to: micFormat), lconv = isLive ? AVAudioConverter(from: inFormat, to: live.fmt) : nil
        // the mic's first channel: on pinDevices' aggregate the output device's own inputs (a headset's mic) come first
        let ch = audioPins.micTail > 0 && inFormat.channelCount > audioPins.micTail ? inFormat.channelCount - audioPins.micTail : 0
        if inFormat.channelCount > 1 { conv?.channelMap = [NSNumber(value: ch)]; lconv?.channelMap = [NSNumber(value: ch)] }
        input.removeTap(onBus: 0)
        let throttle = VoiceMeterThrottle()
        let tapState = audioTap
        let liveClient = live
        let micFmt = micFormat
        try input.tap(onBus: 0, bufferSize: 512, format: inFormat) { [weak self] b, _ in
            let snap = tapState.snapshotInput()
            // GPT-Live: the mic goes to it, not to Apple's recognizer. Muted, it gets silence instead (zeros, never your audio), so its
            // turn detection ends the turn you muted in, and that turn's transcript and hand-off land while muted and are dropped.
            // Without echo cancellation it gets silence while it speaks too, or it would answer its own voice from the speakers
            // (`speaking` outlasts its audio by 0.8 s, which covers the output's latency and the room).
            if let lconv {
                convert(b, lconv, liveClient.fmt).map { liveClient.mic($0, silent: snap.micOff || echoes && snap.voiceOut) }
                guard !snap.micOff, throttle.shouldEmitYou(now: ProcessInfo.processInfo.systemUptime) else { return }
                let l = level(b, channel: Int(ch))
                DispatchQueue.main.async { [weak self] in
                    guard let self else { return }
                    self.meter.you = Array(self.meter.you.dropFirst()) + [l]
                    self.pushVoiceFX()
                }
                return
            }
            guard !snap.micOff, let conv, let m = convert(b, conv, micFmt) else { return }  // muted: nothing for Apple's recognizer or the meter
            snap.request?.append(m)
            guard throttle.shouldEmitYou(now: ProcessInfo.processInfo.systemUptime) else { return }  // ~25Hz UI meter cadence (cuts ~46Hz main-thread spam)
            let l = level(m)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.meter.you = Array(self.meter.you.dropFirst()) + [l]
                self.pushVoiceFX()
            }
        }
        inputTapped = true
        try engine.mainMixerNode.tap(onBus: 0, bufferSize: 1024, format: nil) { [weak self] b, _ in
            let out = tapState.isVoiceOut()
            guard throttle.shouldEmitChief(now: ProcessInfo.processInfo.systemUptime, active: out) else { return }
            if !out {
                DispatchQueue.main.async { [weak self] in
                    guard let self else { return }
                    var next = Array(self.meter.chief.dropFirst()) + [0]
                    if next.allSatisfy({ $0 == 0 }) { throttle.markChiefZeroed(); next = [Float](repeating: 0, count: next.count) }
                    self.meter.chief = next
                    self.pushVoiceFX()
                }
                return
            }
            let l = level(b)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.meter.chief = Array(self.meter.chief.dropFirst()) + [self.speaking > 0 ? l : 0]
                self.pushVoiceFX()
            }
        }
        mixerTapped = true
        engine.prepare()
        try engine.start()
    }

    // speech playback

    /// One line to the player: the voice's own audio if there is one, else Apple's.
    /// A filler line (the wait word) is dropped rather than said in Apple's voice when the chosen voice can't make it: one voice per turn.
    /// `own`: Greenlight's line, not part of Chief's reply (a board command's result, a brief), so cutting a reply off doesn't silence it.
    func say(_ text: String, filler: Bool = false, own: Bool = false) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard on, own || !muted, !t.isEmpty, t.rangeOfCharacter(from: .alphanumerics) != nil else { return }
        lastSpoken = String((lastSpoken + " " + t).suffix(600))
        if !filler {
            clearStatus()
            if let r = core?.run, r.firstTtsMs == nil {
                r.firstTtsMs = Int(((ProcessInfo.processInfo.systemUptime - r.startUptime) * 1000).rounded())
            }
        }  // the reply (or anything said) takes over from the status line; the wait word doesn't
        if isLive {  // GPT-Live and Gemini Live acknowledge by themselves (no filler); without a hand-off (a typed message) they can't speak, and Apple's voice doesn't stand in
            guard !filler, let id = readCall else { return }
            liveDrop = false
            if live.api.holdsCalls { queueRead(id, [t]) } else { liveBuf.append(t) }
            return DispatchQueue.main.async { [weak self] in self?.flushLive() }  // the lines of one burst (a finished reply) go as one
        }
        lines.append(t)
        if lines.count == 1 { caption = t }
        let g = gen
        guard Speech.shared.kind != "apple" else { return apple(t, g) }
        Speech.shared.q.async { [weak self] in  // serial: lines play in order
            guard let self, self.gen == g else { return }
            let raw = Speech.shared.data(t)
            let out: AVAudioPCMBuffer? = raw.flatMap { floatBuf24k($0, format: self.speechFormat) }
            guard let out else {
                let why = raw == nil ? Speech.shared.status : "Couldn't convert the voice's audio"
                return DispatchQueue.main.async { [weak self] in
                    guard let self, self.gen == g, self.on else { return }
                    self.fellBack(why)
                    filler ? self.play(nil, end: true, g) : self.apple(t, g)
                }
            }
            DispatchQueue.main.async { [weak self] in
                guard let self, self.gen == g, self.on else { return }
                self.fallback = ""
                self.play(out, end: true, g)
            }
        }
    }

    /// The chosen voice couldn't say a line, so Apple's says it: why, under the stage while it speaks, and once per reason in the chat (not every line).
    func fellBack(_ why: String) {
        let name = Speech.kinds.first { $0.0 == Speech.shared.kind }?.1 ?? "The chosen voice"
        fallback = why.isEmpty ? "\(name) failed" : why
        guard fallback != toldFallback else { return }
        toldFallback = fallback
        core?.msgs.append(Msg(.note, "Speaking in Apple's voice instead of \(name): \(fallback). Settings → Chat & voice → Test checks it."))
    }

    func apple(_ t: String, _ g: Int) {
        guard g == gen else { return }
        appleSpeech.speak(t, gen: g)
    }

    /// end: marks the line's end in the player (allocates a 1-frame sentinel only when buf is nil). Always touches AVAudioEngine/player on the main thread.
    func play(_ buf: AVAudioPCMBuffer?, end: Bool, _ g: Int) {
        let work = { [weak self] in
            guard let self, self.gen == g, self.on, self.engine.attachedNodes.contains(self.player) else { return }
            var out = buf
            if out == nil && end { out = AVAudioPCMBuffer(pcmFormat: self.speechFormat, frameCapacity: 1); out?.frameLength = 1 }
            guard let out else { return }
            self.speaking += 1
            self.player.scheduleBuffer(out, completionCallbackType: .dataPlayedBack) { [weak self] _ in
                DispatchQueue.main.async {
                    guard let self, self.gen == g else { return }
                    self.speaking = max(0, self.speaking - 1)
                    if end { if !self.lines.isEmpty { self.lines.removeFirst() }; self.caption = self.lines.first ?? self.caption }
                    if self.speaking == 0 && self.lines.isEmpty && self.on { self.ending ? self.stopAll() : self.listen() }  // Chief's echo is in that request
                }
            }
            if !self.player.isPlaying && self.engine.isRunning { try? self.player.start() }  // play() raises on a stopped engine
        }
        if Thread.isMainThread { work() } else { DispatchQueue.main.async(execute: work) }
    }

    /// Stop talking (you cut in, or said stop); the turn itself goes on.
    func hush() {
        muted = true
        if isLive {
            if !live.api.holdsCalls || liveTurnOpen || !livePendingReads.isEmpty { liveDrop = true }
            dropReads()
        }
        silence()
    }

    /// Drops what's playing and queued to play. The reply isn't muted: its next line is said.
    func silence() {
        gen += 1
        appleSpeech.stop()
        player.stop()
        speaking = 0; lines = []
    }

    /// Live backend audio: GPT-Live's streams all the time, silence between turns; Gemini Live's only while it speaks.
    /// Play from the first loud piece until 0.8 s of quiet or (Gemini Live) the turn's end has played.
    func liveAudio(_ d: Data) {
        liveAudioReady(byteCount: d.count, isAudible: audible(d), buf: floatBuf24k(d, format: speechFormat))
    }

    /// Pre-decoded Live audio path (audible RMS + 24 kHz Float32 conversion already completed off the main thread on `live.q`).
    func liveAudioReady(byteCount: Int, isAudible: Bool, buf: AVAudioPCMBuffer?) {
        quietFor = isAudible ? 0 : quietFor + Double(byteCount) / 48000
        guard !liveDrop, on, engine.attachedNodes.contains(player), !live.api.holdsCalls || engine.isRunning else {
            if speaking > 0 { speaking = 0; newCaption = true }
            return
        }
        if live.api.holdsCalls && isAudible {
            if !liveTurnOpen {
                liveTurnOpen = true
                if !livePendingReads.isEmpty { livePendingReads.removeFirst() }
            }
        }
        if speaking == 0 {
            guard quietFor == 0 else { return }
            speaking = 1
            let cushion = AVAudioPCMBuffer(pcmFormat: speechFormat, frameCapacity: 960)!  // 40 ms of silence @ 24 kHz: room for network jitter
            cushion.frameLength = 960
            player.scheduleBuffer(cushion)
        }
        if isAudible { liveAudioSeq += 1 }
        if let buf { player.scheduleBuffer(buf) }
        if !player.isPlaying && engine.isRunning { try? player.start() }
        if quietFor > 0.8 && !live.api.holdsCalls { quiet() }  // Gemini Live's pauses are inside its turn: its end is turnComplete
    }

    func quiet(stopPlayer: Bool = false) {
        if stopPlayer && engine.attachedNodes.contains(player) { player.stop() }
        speaking = 0; newCaption = true
        if ending && awaiting == nil && liveBuf.isEmpty && reads.isEmpty { return stopAll() }  // it has said the goodbye, not just its own "okay"
        moveIfIdle()
    }

    /// Gemini Live's turn is over: speaking ends immediately when hardware AEC (`vp`) is active, or 0.5 s after what it sent
    /// has played when echo cancellation is off (to cover room echo for the mic gate), unless more came meanwhile.
    func liveTurnDone() {
        liveDrop = false
        if liveTurnOpen { liveTurnOpen = false } else if !livePendingReads.isEmpty { livePendingReads.removeFirst() }
        guard speaking > 0 else { return moveIfIdle() }
        guard engine.attachedNodes.contains(player), engine.isRunning, player.isPlaying else {
            return quiet(stopPlayer: true)
        }
        let n = liveAudioSeq, tail = vp ? 0.0 : 0.5, mark = AVAudioPCMBuffer(pcmFormat: speechFormat, frameCapacity: 1)!
        mark.frameLength = 1
        let cbType: AVAudioPlayerNodeCompletionCallbackType = engine.isInManualRenderingMode ? .dataConsumed : .dataPlayedBack
        player.scheduleBuffer(mark, completionCallbackType: cbType) { [weak self] _ in
            DispatchQueue.main.async {
                guard let self, self.on, self.liveAudioSeq == n, self.speaking > 0 else { return }
                if tail == 0 {
                    self.quiet(stopPlayer: true)
                } else {
                    self.scheduleLiveTail(tail) { [weak self] in
                        guard let self, self.on, self.liveAudioSeq == n, self.speaking > 0 else { return }
                        self.quiet(stopPlayer: true)
                    }
                }
            }
        }
    }
}

/// Picking a GPT-Live or Gemini Live voice in Settings (or Test) says livePreviewLine in it (Gemini Live's once previewKick asks it to).
/// One preview at a time: a new pick, Stop, closing Settings, changing the speaking voice or starting voice mode ends the last one.
/// None while voice mode is on (that would talk over it) or while the Mac is muted. Its engine is output-only: the mic isn't touched.
final class LivePreview: ObservableObject, @unchecked Sendable {
    private static let sharedLock = OSAllocatedUnfairLock<LivePreview?>(initialState: nil)
    /// Whether the singleton has been initialized (used by tests to verify lazy Settings tabs).
    static var isInitialized: Bool { sharedLock.withLock { $0 != nil } }
    /// The existing singleton if already initialized, without lazily constructing it.
    static var existing: LivePreview? { sharedLock.withLock { $0 } }
    static func resetForTesting() {
        let old = sharedLock.withLock { s -> LivePreview? in
            let prev = s
            s = nil
            return prev
        }
        old?.stop()
    }
    static var shared: LivePreview {
        sharedLock.withLock { s in
            if let existing = s { return existing }
            let created = LivePreview()
            s = created
            return created
        }
    }
    enum Phase: Equatable { case idle, loading(String), playing(String), played(String), skipped(String), failed(String, String) }
    @Published private(set) var phase = Phase.idle
    private(set) var said = "", gen = 0, opened = 0
    /// Optional loopback endpoint override for offline preview tests.
    var testEndpoint: (host: String, port: UInt16, tls: Bool)?
    /// Render audio into an offline manual-rendering engine instead of opening a CoreAudio I/O device.
    let manualRender: Bool
    private(set) var testVolume: Float?  // latched when the engine starts (offline renders can tear down before a test polls)
    private var live: LiveVoice?, engine: AVAudioEngine?, node: AVAudioPlayerNode?, conv: AVAudioConverter?, feed: Timer?
    private(set) var scheduled = 0, played = 0
    private var track = PreviewTrack(), closed = false, api = LiveAPI.openAI
    private let out = AVAudioFormat(standardFormatWithSampleRate: 22050, channels: 1)!

    init(manualRender: Bool = false) { self.manualRender = manualRender }
    var busy: Bool { if case .loading = phase { return true }; if case .playing = phase { return true }; return false }

    /// What Settings shows under the voice picker.
    var hint: String? {
        switch phase {
        case .idle: return nil
        case .loading(let v): return "Getting \(v.capitalized)’s voice…"
        case .playing(let v): return "Playing \(v.capitalized)…"
        case .played(let v): return "That was \(v.capitalized). Voice mode uses it from its next start."
        case .skipped(let why): return why
        case .failed(let v, let why): return "Couldn’t preview \(v.capitalized): \(why)"
        }
    }

    /// key is read only once a quick run through the menu settles (each pick would otherwise open a session).
    func play(_ voice: String, voiceOn: Bool, muted: Bool = outputMuted(), settle: Double = 0.35, api: LiveAPI = .openAI, key: (() -> String?)? = nil) {
        stop()
        testVolume = nil
        Speech.shared.tester?.stop()  // an earlier Test line in another voice
        if voiceOn { return phase = .skipped("\(LivePreview.voiceOnNote), so no preview (it would talk over it). \(voice.capitalized) takes over next time voice mode starts.") }
        if muted { return phase = .skipped("This Mac’s sound is muted: unmute it, then press ▶ to hear \(voice.capitalized).") }
        let g = gen
        phase = .loading(voice); self.api = api
        let key = key ?? api.key
        DispatchQueue.main.asyncAfter(deadline: .now() + settle) { [weak self] in
            guard let self, self.gen == g else { return }
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                let k = key()
                DispatchQueue.main.async { self?.begin(voice, k, g) }
            }  // the key may wait on your shell: never on main
        }
    }

    func stop() {
        teardown()  // bumps gen: its timers and callbacks are void
        phase = .idle
    }

    /// Voice mode ended: its "voice mode is on" note no longer applies (a muted one still does).
    func voiceModeEnded() {
        if case .skipped(let why) = phase, why.hasPrefix(LivePreview.voiceOnNote) { phase = .idle }
    }

    /// A key was saved or removed. A new OpenAI key (or removing the Keychain override when OPENAI_API_KEY is set)
    /// may fix a failure, so ▶ is worth another try, and a preview still starting on the old key is stopped (its refusal
    /// would land after the save). Removing a key with no fallback fixes nothing.
    func keyChanged(_ account: String, to v: String, hasFallback: Bool = false) {
        guard account == "openai" || account == "gemini", !v.isEmpty || hasFallback else { return }
        switch phase { case .loading: stop(); case .failed: phase = .idle; default: break }
    }
    static let voiceOnNote = "Voice mode is on"

    private func begin(_ voice: String, _ key: String?, _ g: Int) {
        guard g == gen else { return }
        guard let k = key, !k.isEmpty else { return fail(voice, "it needs the \(api.keyName) key (Set key… above, or export \(api.env.name) and relaunch), or the Keychain didn’t let Greenlight read it") }
        let e = AVAudioEngine(), n = AVAudioPlayerNode()
        do {
            if manualRender { try e.enableManualRenderingMode(.offline, format: out, maximumFrameCount: 4096) }
            else if !AudioPick.output.uid.isEmpty { e.outputNode.pin(.output) }  // a new engine: with nothing picked it follows the default
            e.attach(n)
            if unittest { e.mainMixerNode.outputVolume = 0 }  // --unittest's loopback tone would beep the speakers on every run; the engine still runs, so playback callbacks are still tested
            try e.link(n, to: e.mainMixerNode, format: out); try e.start(); try n.start()
        } catch { return fail(voice, "the audio output didn’t start (\(error.localizedDescription))") }
        testVolume = e.mainMixerNode.outputVolume
        engine = e; node = n; track = PreviewTrack(); said = ""; scheduled = 0; played = 0; closed = false; opened += 1
        let l = LiveVoice()
        l.api = api
        if let ep = testEndpoint { l.endpoint = ep }
        live = l
        l.open(k, voice: voice, preview: true) { [weak self] ev in self?.on(ev, voice, g) }
        if let kick = api.previewKick { l.send(kick) }  // Gemini Live: once it has answered the setup
        let tenth = AVAudioFrameCount(l.fmt.sampleRate / 10), silence = AVAudioPCMBuffer(pcmFormat: l.fmt, frameCapacity: tenth)!  // zeroed: 100 ms of quiet
        silence.frameLength = tenth
        let t = Timer(timeInterval: 0.1, repeats: true) { _ in l.mic(silence) }
        RunLoop.main.add(t, forMode: .common)  // and while the voice menu is open
        feed = t
        DispatchQueue.main.asyncAfter(deadline: .now() + 12) { [weak self] in
            if let self, self.gen == g, !self.track.spoke { self.fail(voice, "\(self.api.name) didn’t speak within 12 s") }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 20) { [weak self] in if let self, self.gen == g { self.finish(voice) } }  // a lost playback callback, or audio that stopped without the quiet
    }

    private func on(_ e: LiveEvent, _ voice: String, _ g: Int) {
        guard g == gen else { return }
        switch e {
        case .said(let d): said += d
        case .audio(let d): audio(d, voice, g)
        case .failed(_, let m): if !track.spoke { fail(voice, "\(api.name): \(m)") }  // e.g. "Voice session access denied." for a voice it lacks
        case .closed(let why): if !track.spoke { fail(voice, "\(api.name) \(why)") } else { closeSession(voice) }
        case .turnDone: if track.spoke { closeSession(voice) }  // Gemini Live sends no silence after it: its turn's end is the line's
        default: break
        }
    }

    private func audio(_ d: Data, _ voice: String, _ g: Int) {
        guard !closed else { return }
        let (play, done) = track.take(d)
        if play, let n = node, let b = Speech.shared.buffer(d) {
            if conv == nil { conv = AVAudioConverter(from: b.format, to: out) }
            if let c = conv, let o = convert(b, c, out) {
                if phase == .loading(voice) { phase = .playing(voice) }
                scheduled += 1
                let offline = engine?.isInManualRenderingMode == true
                n.scheduleBuffer(o, completionCallbackType: offline ? .dataRendered : .dataPlayedBack) { [weak self] _ in
                    DispatchQueue.main.async {
                        guard let self, self.gen == g else { return }
                        self.played += 1
                        if self.closed && self.played >= self.scheduled { self.finish(voice) }
                    }
                }
                if offline, !renderOffline(o.frameLength, voice: voice) { return }
            }
        }
        if done { closeSession(voice) }
    }

    /// Pulls frames through an offline `AVAudioEngine` so `.dataRendered` callbacks fire without hardware audio.
    private func renderOffline(_ frames: AVAudioFrameCount, voice: String) -> Bool {
        guard let e = engine, e.isInManualRenderingMode,
              let scratch = AVAudioPCMBuffer(pcmFormat: out, frameCapacity: 4096) else { return true }
        var rem = frames
        while rem > 0 {
            let chunk = min(rem, scratch.frameCapacity)
            do {
                let status = try e.renderOffline(chunk, to: scratch)
                guard status == .success else {
                    fail(voice, "offline audio render failed (\(status.rawValue))")
                    return false
                }
            } catch {
                fail(voice, "offline audio render failed (\(error.localizedDescription))")
                return false
            }
            let rendered = scratch.frameLength > 0 ? min(rem, scratch.frameLength) : chunk
            rem -= rendered
        }
        return true
    }

    /// The line is over: no more audio from it, and the session goes; what's queued still plays out.
    private func closeSession(_ voice: String) {
        guard !closed else { return }
        closed = true
        feed?.invalidate(); feed = nil
        live?.close(); live = nil
        // Offline manual rendering needs one trailing render quantum past the last scheduled frame so
        // AVAudioPlayerNode retires the final buffer and fires its `.dataRendered` callback.
        if engine?.isInManualRenderingMode == true, played < scheduled, !renderOffline(4096, voice: voice) { return }
        if played >= scheduled { finish(voice) }
    }

    private func finish(_ voice: String) { teardown(); phase = .played(voice) }
    private func fail(_ voice: String, _ why: String) { liveLog.error("\(self.api.name, privacy: .public) preview: \(why, privacy: .public)"); teardown(); phase = .failed(voice, why) }
    private func teardown() {
        gen += 1  // its timers and late callbacks are void, so they can't replace how it ended
        feed?.invalidate(); feed = nil
        live?.close(); live = nil
        node?.stop(); engine?.stop(); node = nil; engine = nil; conv = nil
        closed = true
    }
}
