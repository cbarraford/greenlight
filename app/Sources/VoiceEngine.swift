import AppKit
import AVFoundation
import Carbon
import Combine
import CoreAudio
import CryptoKit
import Network
import os
import Security
import Speech
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications
import WebKit

/// Voice mode. One audio engine: the mic, voice-processed so Chief's own voice is cancelled out of it, into on-device speech
/// recognition; Chief's speech out through a player node whose mix draws its waveform. The mic is on only while `on`.
final class Voice: NSObject, ObservableObject {
    weak var core: Core?
    @Published var on = false
    @Published var heard = ""  // your turn so far
    let meter = Meter()
    @Published var caption = ""  // the sentence Chief is saying
    /// The chat and stage look: Default or Phosphor (a parked look's stored id opens as Default). Read its colours through
    /// lookNamed(look.id) where the appearance matters: Default follows it.
    @Published var look = lookNamed(ud.string(forKey: "stageStyle")) {
        didSet {
            ud.set(look.id, forKey: "stageStyle"); chatLookId = look.id; core?.look += 1
            for v in Voice.all.allObjects where v !== self && v.look.id != look.id { v.look = look }  // one style for every window's chat and stage
            if stageWebLoaded {
                stageWeb.appearance = stageAppearance
                if stageNav?.ready == true { stageWeb.evaluateJavaScript(look.vars) }  // safety-ok: hardcoded Theme look.vars
                else if let q = stageNav?.queued { stageNav?.queued = q + ";\n" + look.vars }
            }
            core?.canvas.retheme()  // typed chat's canvas wears the look too (#208)
        }
    }
    @Published var captions = ud.object(forKey: "captions") as? Bool ?? true {
        didSet { ud.set(captions, forKey: "captions"); spread(\.captions) }
    }
    /// Settings ▸ Thinking motion: the stage's field of needles while Chief works, which lands as the lines of what it shows
    /// (stage.html's fx). On unless turned off; Reduce Motion keeps the stage still either way.
    @Published var thinkingMotion = ud.object(forKey: "thinkingMotion") as? Bool ?? true {
        didSet {
            ud.set(thinkingMotion, forKey: "thinkingMotion")
            spread(\.thinkingMotion)  // Settings sets the main chat's: every window's stage
            // While the page loads, the queued call still carries the old value: correct it there.
            if stageNav?.ready == true { stageWeb.evaluateJavaScript(motionVars) } else if let q = stageNav?.queued { stageNav?.queued = q + ";\n" + motionVars }  // safety-ok: a hardcoded on/off
            core?.canvas.retheme()  // the chat canvas too (#208)
        }
    }
    var stageQueued: String? { stageNav?.queued }  // the call waiting for the stage page to load (VoiceTests)
    /// The stage's side of thinkingMotion: data-motion on its root, which it reads as each wait begins (and mid-thought).
    /// Its visual first (one of ThinkingVisual's fixed ids), so a call still ends on the motion setting.
    var motionVars: String { "document.documentElement.dataset.visual = '\(thinkingVisual.rawValue)'; " + (thinkingMotion ? "document.documentElement.dataset.motion = 'on';" : "document.documentElement.dataset.motion = 'off';") }
    /// Settings ▸ Thinking visual: what the stage draws while Chief works (stage.html's VISUALS, sent as data-visual with motionVars).
    /// An unknown saved id is Phyllotaxis.
    @Published var thinkingVisual = ThinkingVisual(rawValue: ud.string(forKey: "thinkingVisual") ?? "") ?? .phyllotaxis {
        didSet {
            ud.set(thinkingVisual.rawValue, forKey: "thinkingVisual")
            spread(\.thinkingVisual)
            if stageNav?.ready == true { stageWeb.evaluateJavaScript(motionVars) } else if let q = stageNav?.queued { stageNav?.queued = q + ";\n" + motionVars }  // safety-ok: fixed enum ids
            core?.canvas.retheme()
        }
    }
    @Published var transcript = false {  // the chat instead of the stage
        didSet { if !transcript, on { pushVoiceFX(force: true) } }
    }
    @Published var speaking = 0 {  // speech buffers queued and not yet played
        didSet {
            guard (oldValue > 0) != (speaking > 0) else { return }
            lock.lock(); voiceOut = speaking > 0; lock.unlock()
            pushVoiceFX(force: true)
        }
    }
    @Published var fallback = ""  // why Apple's voice is standing in for the chosen one ("" when it isn't)
    var toldFallback = ""  // the reason the chat was last told, so each is said once
    var claimedAt = 0.0  // when this app's voice mode started, for voiceYields (another Greenlight starting later takes over)
    var bargeIn: Bool { ud.object(forKey: "voiceBargeIn") as? Bool ?? true }
    var pause: Double { ud.object(forKey: "voicePause") as? Double ?? 1.1 }  // seconds of quiet that end your turn; hardware and rooms differ
    var engine = AVAudioEngine()  // replaced by freshEngine() after a start that failed
    let player = AVAudioPlayerNode(), synth = AVSpeechSynthesizer()
    let speechFormat = AVAudioFormat(standardFormatWithSampleRate: 22050, channels: 1)!, micFormat = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
    let rec = SFSpeechRecognizer(locale: Locale(identifier: "en-US")), lock = NSLock()
    var request: SFSpeechAudioBufferRecognitionRequest?, task: SFSpeechRecognitionTask?, endTurn: DispatchWorkItem?
    var vp = false  // echo cancellation took; without it Chief can't be interrupted (it would hear itself)
    var pinned = false  // this engine's devices were set from Settings: restarts re-pin them, and stopping replaces it
    var inputTapped = false, mixerTapped = false  // avoid lazily opening inputNode/mainMixerNode in stopAll/freshEngine when never tapped
    var waitWord = "One minute"
    var ending = false  // Chief said [voice: off]: stop once it's done speaking
    var muted = false  // you cut in or said stop: the rest of this reply stays unspoken
    /// You muted the mic (the header's mic button, ⇧⌘M): nothing it hears reaches Apple's recognizer or GPT-Live (which gets silence),
    /// and the turn you were in the middle of is dropped. The engine keeps running so Chief can still speak (and its echo cancellation stays set up),
    /// so macOS still shows the mic in use. Each voice mode starts unmuted.
    @Published private(set) var micMuted = false
    private var micOff = false  // micMuted for the mic's tap on the audio thread, under `lock`
    /// Settings ▸ Echo cancellation. Off skips macOS's voice processing, which is reported to turn the mic down for every other app
    /// recording it and to keep what voice mode plays out of a screen recording. Then Chief can't be talked over.
    var echoCancel: Bool { ud.object(forKey: "voiceEcho") as? Bool ?? true }
    var echoOn = true  // echoCancel as this voice mode started: a restart (a headset in or out) mustn't change it under a running unit
    private var voiceOut = false  // speaking > 0 for the mic's tap on the audio thread, under `lock`
    var mutes = 0  // each mute bumps it: a hand-off scheduled before one is dropped
    var said = 0, lastSpoken = "", lastHeard = "", lines = [String](), gen = 0, synthConv: AVAudioConverter?, voiceConv: AVAudioConverter?
    var drawSeq = 0, chiefDrew = false, shown = false
    /// The instant card (or one you picked) is up this turn: a gist alone doesn't replace it, only Chief's own detail (#208).
    var instantUp = false
    /// The [screen] text streaming to the stage (#208): this turn's stream began, the newest text not yet sent, a send on its way.
    /// streamGen moves on when a stream ends, so a send scheduled for it never lands on a later one.
    var streamed = false, streamNext: [String: Any]?, streamDue = false, streamLast: [String: Any]?, streamGen = 0
    /// The trail's turn (#208): its number, when it began (nil between turns), and how many draws it has had.
    var turnNo = 0, turnAt: Date?, turnDraws = 0
    static var turnSeq = 0
    /// The stage's status line (#176): when this turn last said something (or showed a line), the lines it showed, a line on its
    /// way, and whether the strip shows one. statusSeq moves on each clear, so a line asked for before it doesn't land.
    var quietSince = Date(), statusShown = [String](), statusAsking = false, statusUp = false, statusSeq = 0, tickGen = 0
    /// GPT-Live or Gemini Live (Speech kind "live" or "gemini", fixed as voice mode starts): it listens, takes turns and speaks; Chief does the work.
    let live = LiveVoice()
    var isLive = false, liveUp = false
    var delegation: String?  // the latest hand-off: GPT-Live reads Chief's lines under it (Gemini Live reads under each turn's own call)
    var liveDrop = false  // you said stop: what it was still saying isn't played
    var quietFor = 0.0, newCaption = true, liveOut: AVAudioConverter?, toldLive = Set<String>()
    var liveBuf = [String](), awaiting: String?, liveSaid = "", liveSeq = 0  // liveBuf: GPT-Live's lines not yet handed over; awaiting (both voices): the cue of the last batch it hasn't begun
    var awaitCall: String?  // the call that batch went under
    // Gemini Live: each hand-off is a call that stays open until something answers it.
    var calls = Set<String>()  // handed to Chief: each one's queued turn carries it (Run.handOff), and its lines are read under it
    var asking = Set<String>()  // just made, not yet handed off
    var heardTakes = 0  // hand-offs that took what you said so far: a call that came with your words sees whether another took them
    var reads = [(call: String, lines: [String], over: Bool)]()  // Chief's lines to read, in order, each under its call; `over`: its reply ends here
    var liveAudioSeq = 0  // its audio so far: a turn's end waits for the newest
    var liveMoving = false  // it warned the connection ends soon: it moves between turns (moveIfIdle)
    var handleFresh = true  // no reading since a handle that came with no call open (one from before a reading goes back to before it)
    var handleWait = 10.0  // how long a move waits for one, then goes with the handle it has (Google's close would use that one too)
    var lastIn = Date.distantPast, inPause = 3.0  // when it last heard you; a move waits this long for what you said to be handed off
    var handOffDelay = 0.4  // how long handOffSoon waits for trailing input transcription (up to 3 tries)
    var lastResume = Date.distantPast  // when a close last sent it to a new connection: another close within a minute ends voice mode
    static let best: AVSpeechSynthesisVoice? = {
        let en = AVSpeechSynthesisVoice.speechVoices().filter { $0.language.hasPrefix("en") }
        let rank = { (v: AVSpeechSynthesisVoice) in (v.quality.rawValue, v.language == "en-US" ? 1 : 0) }
        return en.first { $0.identifier == ud.string(forKey: "voiceName") } ?? en.max { rank($0) < rank($1) } ?? AVSpeechSynthesisVoice(language: "en-US")
    }()

    final class StageNav: NSObject, WKNavigationDelegate, WKUIDelegate {  // the chat's canvas (#208) uses it too
        let stageURL: URL?
        var ready = false, queued: String?, flushedQueue = false
        init(_ u: URL?) { stageURL = u }
        var loaded: (() -> Void)?  // a fresh page (the first, or one WebKit reloaded) has none of what was sent to the last
        func webView(_ w: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) { ready = false }
        func webView(_ w: WKWebView, didFinish navigation: WKNavigation!) {
            ready = true
            flushedQueue = queued != nil
            if let q = queued { queued = nil; w.evaluateJavaScript(q) }  // safety-ok: queued only by Voice.js() with JSONSerialization args
            loaded?()
            flushedQueue = false
        }
        var option: ((Int) -> Void)?  // an option button you clicked (#208)
        var ws: ((StageWsAction, Int) -> Void)?  // a workspace link you clicked (#14): its index only
        func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            switch stageNavDecision(a.request.url, stagePath: stageURL?.path, clicked: a.navigationType == .linkActivated, mainFrame: a.sourceFrame.isMainFrame) {
            case .allow: decisionHandler(.allow)
            case .cancel: decisionHandler(.cancel)
            case .open(let u): decisionHandler(.cancel); NSWorkspace.shared.open(u)  // in the browser, never in the stage
            case .option(let i): decisionHandler(.cancel); option?(i)
            case .ws(let a, let i): decisionHandler(.cancel); ws?(a, i)
            }
        }
        func webView(_ w: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? { nil }
    }
    /// Phosphor always wears dark; Default follows its window (nil), so the stage flips with the app.
    var stageAppearance: NSAppearance? { look.id == "phosphor" ? NSAppearance(named: .darkAqua) : nil }
    private var stageNav: StageNav?
    private(set) var stageWebLoaded = false
    /// Returns `stageWeb` only if already instantiated, so passive probes never force-create a hidden WebView.
    var loadedStageWeb: WKWebView? { stageWebLoaded ? stageWeb : nil }
    lazy var stageWeb: WKWebView = {  // no message handlers: nothing on the stage can reach the app
        stageWebLoaded = true
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        UITestServer.installErrorCollector(cfg)
        let u = page("stage")
        let nav = StageNav(u); stageNav = nav
        nav.option = { [weak self] i in self?.pickOption(i) }
        nav.ws = { [weak self] a, i in guard let self, self.on else { return }; self.core?.stageAct(a, self.targets.name(i)) }
        nav.loaded = { [weak self] in guard let self else { return }; if self.stageNav?.flushedQueue != true { self.targets = StageTargets() }; self.targetsSent = nil; self.refsSent = nil; if let c = self.core { self.refs(c.pucks) }; if self.on { self.pushVoiceFX(force: true) } }  // the chips and reactive state again (#208)
        let v = WKWebView(frame: .zero, configuration: cfg)
        v.navigationDelegate = nav; v.uiDelegate = nav
        v.setValue(false, forKey: "drawsBackground")
        v.appearance = stageAppearance  // Phosphor's dark, else the window's
        if let u { v.loadFileURL(u, allowingReadAccessTo: u) }
        return v
    }()
    func js(_ f: String, _ args: [Any]) {
        guard JSONSerialization.isValidJSONObject(args),
              let d = try? JSONSerialization.data(withJSONObject: args), let a = String(data: d, encoding: .utf8) else { return }
        let code = "(s => { \(delegate.themeVars()) \(look.vars) \(motionVars) })(document.documentElement.style); \(f)(...\(a))"
        _ = stageWeb
        if stageNav?.ready == true { stageWeb.evaluateJavaScript(code) }  // safety-ok: JSONSerialization args + hardcoded look.vars
        else { stageNav?.queued = (stageNav?.queued).map { $0 + ";\n" + code } ?? code }  // every call waits for the page, in order: the MR chips' map too (#208)
    }
    /// A draw on the stage, and its `stage` event (#208): which draw, who asked for it (chief, dwim, app), the card's kind
    /// and when in the turn it landed. `mark` is the turn as it was asked for, for a draw that lands later. Tokens and numbers only.
    func put(_ f: String, _ args: [Any], by: String, mark: (turn: Int, at: Date?)? = nil, extra: [String: Any] = [:]) {
        js(f, args)
        let m = mark ?? (turnNo, turnAt)
        var e: [String: Any] = ["draw": stageDraw(f), "by": by]
        if let k = stageCardKind(f, args.first) { e["card"] = k }
        if let at = m.at {  // in a turn: a draw between turns (the app's cards, a watch or check-in turn) belongs to none
            e["turn"] = m.turn; e["at"] = (Date().timeIntervalSince(at) * 1000).rounded() / 1000
            if m.turn == turnNo { turnDraws += 1; e["n"] = turnDraws }
        }
        Diag.event("stage", e.merging(extra) { a, _ in a })
    }
    var turnMark: (turn: Int, at: Date?) { (turnNo, turnAt) }
    /// The MR status chips the stage has (#208): the snapshot's refs as tone and label. The first map goes whole; after that
    /// only what changed, so a chip on a card already up updates in place with no redraw and no model call.
    var refsSent: [String: [String: String]]?
    /// The options the last reply offered, as the stage shows them (#208): a click names only an index; this is where its text is.
    var stageOptions = [String]()
    func pickOption(_ i: Int) {
        guard on, stageOptions.indices.contains(i), let c = core else { return }
        let o = stageOptions[i]; stageOptions = []; js("stage.options", [[String]()])
        if let m = c.msgs.last(where: { !$0.options.isEmpty }), m.options.contains(o) { c.choose(m, o) } else { c.send(o) }  // as if you'd said it
    }
    /// The workspaces the stage links to (#14): the app's list, and the page's map of it as last sent.
    var targets = StageTargets(), targetsSent: [String: Int]?
    func refs(_ pucks: [[String: Any]]) {
        guard on else { refsSent = nil; targetsSent = nil; return }  // the stage gets the whole map again when voice mode next starts
        let keys = targets.update(pucks)
        if keys != targetsSent || refsSent == nil { js("stage.targets", [keys]); targetsSent = keys }  // before the chips: they link as they come
        let now = refStatus(pucks)
        if let was = refsSent {
            let d = refPatch(was, now)
            if !d.isEmpty { js("stage.patch", [d]) }
        } else { js("stage.refs", [now]) }
        refsSent = now
        board(pucks)
    }
    func wait(_ title: String, _ sub: String) { instantUp = false; idleStage = false; boardUp = false; put("stage.wait", [title, sub], by: "app") }  // drawn over any card
    /// Voice mode is up: the listening card, or, partway through a turn, that turn held with what it's doing (#208).
    func listening() {
        refsSent = nil; if let c = core { refs(c.pucks) }  // a new page (or a new voice mode) starts from the whole map
        if let r = core?.run, !r.watch, !r.checkIn { put("stage.hold", [byline(r, now: Date(), lead: true)], by: "app"); statusUp = true }
        else { idleStage = true; boardUp = false; board(core?.pucks ?? [], first: true) }  // what needs you, or Listening when nothing does
        pushVoiceFX(force: true)
    }
    /// Throttled voice state and audio energy pushed to stage.html's subtle reactive field (~16 Hz while active, immediate on state change).
    var voiceFxAt = 0.0, voiceFxState = "", voiceFxEnergy = -1.0
    func pushVoiceFX(force: Bool = false, thinking: Bool? = nil) {
        guard on, !transcript else { return }
        let p = voiceFXPayload(speaking: speaking > 0, thinking: thinking ?? (core?.run != nil), micMuted: micMuted,
                               youLevel: Double(meter.you.last ?? 0), chiefLevel: Double(meter.chief.last ?? 0))
        let now = ProcessInfo.processInfo.systemUptime
        let changed = p.state != voiceFxState
        guard force || changed || (now - voiceFxAt >= 0.06 && abs(p.energy - voiceFxEnergy) >= 0.02) else { return }
        voiceFxAt = now; voiceFxState = p.state; voiceFxEnergy = p.energy
        if stageNav?.ready == true { stageWeb.callJS("stage.voice", [p.state, p.energy]) }
        else if force { js("stage.voice", [p.state, p.energy]) }
    }
    /// The stage is idle (#208): voice mode's start, before any turn draws. Each snapshot redraws the board in place (the same
    /// card: only what changed moves), or goes to Listening when nothing's left, and back to the board when something is.
    var idleStage = false, boardUp = false
    func board(_ pucks: [[String: Any]], first: Bool = false) {
        guard on, idleStage, core?.run == nil else { return }
        let listen: [Any] = ["Listening", "Say something, or “goodbye” to stop."]
        if let b = idleBoard(pucks) { if boardUp { js("stage.spec", [b]) } else { put("stage.spec", [b], by: "app") }; boardUp = true }  // the trail: when it comes, not each snapshot
        else if first { put("stage.wait", listen, by: "app") }
        else if boardUp { boardUp = false; js("stage.idle", listen) }  // behind a card you went back to, if you did
    }
    func show(_ spec: [String: Any]) {  // a card the app drew (the workspace you switched to): newer than any drawing on its way
        guard on else { return }
        drawSeq += 1; shown = true; instantUp = true; idleStage = false; boardUp = false; put("stage.spec", [spec], by: "app", mark: (turnNo, nil))  // you picked it: never a turn's answer, so never timed
    }

    private var claimObs: NSObjectProtocol?, audioObs: NSObjectProtocol?, resignObs: NSObjectProtocol?, defaultsObs: NSObjectProtocol?, devicesObs: NSObjectProtocol?
    private(set) var pendingRestart: DispatchWorkItem?
    private var pendingWhy: ((Voice) -> Bool)?
    /// A restart in 0.3 s if `still` (or a reason already waiting) holds then: a headset changes both defaults and the device list
    /// at once, so they come as one restart, and a later reason never drops an earlier one.
    func restartSoon(_ still: @escaping (Voice) -> Bool) {
        pendingRestart?.cancel()
        let why: (Voice) -> Bool = pendingWhy.map { prev in { prev($0) || still($0) } } ?? still
        pendingWhy = why
        let w = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.pendingWhy = nil
            if self.on, why(self) { self.restart() }
        }
        pendingRestart = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3, execute: w)
    }
    /// Every chat's voice: the main window's and each second Greenlight Center's (Core.voice).
    static let all = NSHashTable<Voice>.weakObjects()
    /// The voice mode that's on or starting, whichever window's chat it's in (one at a time: start()).
    static var live: Voice? { all.allObjects.first { $0.on || $0.starting } }
    /// A setting each window's Voice keeps its own copy of (stored, read once): this one's value, to every other window's.
    private static var spreading = false
    private func spread<T: Equatable>(_ k: ReferenceWritableKeyPath<Voice, T>) {
        let was = Voice.spreading; Voice.spreading = true; defer { Voice.spreading = was }
        for v in Voice.all.allObjects where v[keyPath: k] != self[keyPath: k] { v[keyPath: k] = self[keyPath: k] }
    }
    /// A chat's dictation (its mic button) is recording: it has the mic, whichever window it's in.
    static var dictating: Bool { all.allObjects.contains { $0.core.map { $0.recording != nil || $0.startingVoice } ?? false } }
    override init() {
        super.init()
        Voice.all.add(self)
        resignObs = NotificationCenter.default.addObserver(forName: NSApplication.didResignActiveNotification, object: nil, queue: .main) { [weak self] _ in
            self?.pttUp()  // the app lost the keys mid-hold: its key-up won't come, so let go now
        }
        // Another Greenlight (Greenlight.app beside a dev copy, which shares its shortcut) started voice mode: one listens and speaks,
        // or each hears you, asks Chief on its own and says its own answer over the other's (one in Apple's voice when its Keychain says no)
        claimObs = DistributedNotificationCenter.default().addObserver(forName: voiceClaim, object: nil, queue: .main) { [weak self] n in
            guard let self, self.on, let at = n.userInfo?["at"] as? Double, let pid = n.userInfo?["pid"] as? Int,
                  voiceYields(mine: (self.claimedAt, Int(getpid())), theirs: (at, pid)) else { return }
            self.stopAll()
            self.core?.msgs.append(Msg(.note, "Voice mode moved to \(n.object as? String ?? "another Greenlight"), so this one stopped listening: two would both answer you, over each other."))
        }
        audioObs = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: nil, queue: .main) { [weak self] n in
            guard let self, self.on, n.object as AnyObject? === self.engine else { return }  // a headset in or out: the engine stopped itself
            self.restart()
        }
        // On pinDevices' one device the side left on System default no longer follows it by itself: a new default restarts onto it
        // (only for a side on the default: not picked, or its pick unplugged)
        defaultsObs = NotificationCenter.default.addObserver(forName: AudioDevices.defaultsChanged, object: nil, queue: .main) { [weak self] n in
            let side: AudioPick = n.userInfo?["input"] as? Bool == true ? .input : .output
            guard let self, self.on, self.joined, side.connected == nil else { return }
            self.restartSoon { $0.joined }
        }
        // A pick plugged back in (or unplugged) while voice mode runs on the default in its place: restart onto it. The engine's own
        // change notice only comes for the device it's on, so it would stay on the stand-in until the next start.
        devicesObs = NotificationCenter.default.addObserver(forName: AudioDevices.listChanged, object: nil, queue: .main) { [weak self] _ in
            guard let self, self.on, self.pinned, self.picksMoved else { return }
            self.restartSoon { $0.pinned && $0.picksMoved }
        }
    }
    deinit {
        if let defaultsObs { NotificationCenter.default.removeObserver(defaultsObs) }
        if let devicesObs { NotificationCenter.default.removeObserver(devicesObs) }
        dropDuplex()  // a closed window's
        if let claimObs { DistributedNotificationCenter.default().removeObserver(claimObs) }
        if let audioObs { NotificationCenter.default.removeObserver(audioObs) }
        if let resignObs { NotificationCenter.default.removeObserver(resignObs) }
    }
    /// The engine stopped itself (a headset in or out): start it again. If it won't, voice mode stops and says so, and the next start
    /// gets a new engine.
    func restart() {
        hush()
        do { try startEngine(); listen() }  // listen() is a no-op on GPT-Live, whose socket stays up
        catch {
            liveLog.error("voice: audio restart failed: \(String(describing: error), privacy: .public)")
            core?.msgs.append(Msg(.note, "Voice mode stopped: the audio didn't restart after the devices changed (\(error.localizedDescription)). Start it again to pick it up."))
            stopAll()
            staleEngine = true
        }
    }

    func toggle() { Diag.event("voice", ["on": !(on || starting)]); on || starting ? stopAll() : start() }  // a press while it's still starting cancels it
    @Published var starting = false  // a start (and its retries) under way: the voice button shows it, and a press cancels it
    var startGen = 0  // stopAll() bumps it, which ends a start still under way
    var staleEngine = false  // the next start begins on a new engine: a restart failed, or this one was pinned to Settings' devices
    func start() {
        guard !on, !starting else { return }
        for v in Voice.all.allObjects where v !== self && (v.on || v.starting) {  // one voice mode in the app: two would both hear you and answer over each other
            v.stopAll()
            v.core?.msgs.append(Msg(.note, "Voice mode moved to another Greenlight Center window, so this one stopped listening."))
        }
        starting = true; startGen += 1
        core?.refused = []  // refusals from before voice mode were shown in the composer: Chief isn't told them now
        start(attempt: 0, gen: startGen)
    }
    /// Waits before each retry of a start that failed: about 3 s in all, then the error is shown.
    static let startRetries = [0.3, 0.8, 1.5]
    func start(attempt: Int, gen g: Int) {
        guard g == startGen else { return }  // cancelled
        guard !on, !Voice.dictating else { starting = false; return }  // dictation has the mic (any window's)
        let api = LiveAPI.of(Speech.shared.kind), live = api != nil  // GPT-Live and Gemini Live hear you themselves: Speech Recognition isn't needed
        let finishAuth: (Bool, Bool) -> Void = { ok, speechOk in DispatchQueue.main.async {
            guard g == self.startGen else { return }
            guard !self.on, !Voice.dictating else { self.starting = false; return }
            guard ok, speechOk else {
                self.starting = false
                self.core?.msgs.append(Msg(.note, "Voice mode needs Microphone and Speech Recognition: System Settings → Privacy & Security → Greenlight."))
                return
            }
            self.isLive = live; self.echoOn = self.echoCancel; if let api { self.live.api = api }
            LivePreview.shared.stop()  // a voice preview would talk over voice mode
            if self.staleEngine { self.freshEngine(); self.staleEngine = false }
            do { try self.startEngine() } catch {
                // The first start often fails with AVAudio -10875 (kAudioUnitErr_FailedInitialization): the voice-processing unit
                // didn't initialize. Retrying the same engine fails the same way, because enabling voice processing again does nothing
                // and the failed unit stays. A second click worked because stopping turned voice processing off. So each retry gets a
                // new engine with its own voice-processing unit, and one click is enough.
                liveLog.error("voice: audio start \(attempt + 1, privacy: .public) failed: \(String(describing: error), privacy: .public)")
                self.freshEngine()
                if attempt < Self.startRetries.count && (error as NSError).domain != "Voice" {  // not when there's no mic: no retry finds one
                    return DispatchQueue.main.asyncAfter(deadline: .now() + Self.startRetries[attempt]) { self.start(attempt: attempt + 1, gen: g) }
                }
                self.core?.msgs.append(Msg(.note, "Voice mode couldn't start the audio: \(error.localizedDescription)"))
                return self.stopAll()
            }
            if attempt > 0 { liveLog.info("voice: audio started on try \(attempt + 1, privacy: .public)") }
            self.starting = false
            self.on = true
            self.fallback = ""; self.toldFallback = ""
            if let r = self.core?.run, !r.watch, !r.checkIn { self.startStatus(r) }  // started partway through a turn: it gets lines too
            self.claimedAt = Date().timeIntervalSince1970
            DistributedNotificationCenter.default().postNotificationName(voiceClaim, object: Bundle.main.bundleIdentifier ?? ProcessInfo.processInfo.processName,
                                                                         userInfo: ["at": self.claimedAt, "pid": Int(getpid())], deliverImmediately: true)
            if live { return self.openLive() }
            Speech.shared.warm()  // a fresh try at a voice that failed last time
            if self.ptt { self.setMicMuted(true) }  // push to talk: nothing's heard until you hold to talk
            self.listen()
            self.listening()
        }}
        AVCaptureDevice.requestAccess(for: .audio) { ok in
            if live { finishAuth(ok, true) } else { SFSpeechRecognizer.requestAuthorization { st in finishAuth(ok, st == .authorized) } }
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
        let old = duplex, dev = mic == out ? mic : duplexDevice(mic, out)
        guard var id = dev else { return liveLog.error("voice: couldn't join the mic and the output") }
        let set = input.withUnit { u in u.map { AudioUnitSetProperty($0, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &id, UInt32(MemoryLayout<AudioDeviceID>.size)) } }
        guard set == noErr else {  // still on the old device: keep it, and drop the new aggregate
            if mic != out { AudioHardwareDestroyAggregateDevice(id) }
            return liveLog.error("voice: couldn't move to the mic and the output")
        }
        duplex = mic == out ? nil : id; joined = true
        micTail = mic == out ? 0 : UInt32(audioChannels(mic, kAudioDevicePropertyScopeInput))  // the aggregate lists the output's inputs first
        if let old { AudioHardwareDestroyAggregateDevice(old) }
    }
    private var duplex: AudioObjectID?  // pinDevices' aggregate, while the engine is on it
    private var micTail = UInt32(0)  // on the aggregate, the mic's channels: the last of the engine's input
    private var joined = false  // the unit is on one device pinDevices chose (the aggregate, or the mic that's also the output)
    private var pinnedUIDs = ["", ""], pinnedPicks: [AudioObjectID?] = [nil, nil]  // the picks at the last pin, and where each was
    private static func connectedPicks() -> [AudioObjectID?] { [AudioPick.input.connected, AudioPick.output.connected] }
    func notePins() { pinnedUIDs = [AudioPick.input.uid, AudioPick.output.uid]; pinnedPicks = Self.connectedPicks() }
    /// A pick plugged in or out since the last pin, each side on its own. A pick changed in Settings isn't a reason to restart (any
    /// restart takes it), and doesn't hide the other side's.
    private var picksMoved: Bool {
        let uids = [AudioPick.input.uid, AudioPick.output.uid], now = Self.connectedPicks()
        return (0..<2).contains { pinnedUIDs[$0] == uids[$0] && pinnedPicks[$0] != now[$0] }
    }
    func dropDuplex() { if let duplex { AudioHardwareDestroyAggregateDevice(duplex) }; duplex = nil; micTail = 0; joined = false }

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
        let conv = AVAudioConverter(from: inFormat, to: micFormat), lconv = isLive ? AVAudioConverter(from: inFormat, to: live.fmt) : nil
        // the mic's first channel: on pinDevices' aggregate the output device's own inputs (a headset's mic) come first
        let ch = micTail > 0 && inFormat.channelCount > micTail ? inFormat.channelCount - micTail : 0
        if inFormat.channelCount > 1 { conv?.channelMap = [NSNumber(value: ch)]; lconv?.channelMap = [NSNumber(value: ch)] }
        input.removeTap(onBus: 0)
        try input.tap(onBus: 0, bufferSize: 1024, format: inFormat) { [weak self] b, _ in
            guard let self else { return }
            self.lock.lock(); let r = self.request, off = self.micOff, out = self.voiceOut; self.lock.unlock()
            // GPT-Live: the mic goes to it, not to Apple's recognizer. Muted, it gets silence instead (zeros, never your audio), so its
            // turn detection ends the turn you muted in, and that turn's transcript and hand-off land while muted and are dropped.
            // Without echo cancellation it gets silence while it speaks too, or it would answer its own voice from the speakers
            // (`speaking` outlasts its audio by 0.8 s, which covers the output's latency and the room).
            if let lconv { convert(b, lconv, self.live.fmt).map { self.live.mic($0, silent: off || echoes && out) } }
            guard !off, let conv, let m = convert(b, conv, self.micFormat) else { return }  // muted: nothing for Apple's recognizer or the meter
            r?.append(m)
            let l = level(m)
            DispatchQueue.main.async { self.meter.you = Array(self.meter.you.dropFirst()) + [l]; self.pushVoiceFX() }
        }
        inputTapped = true
        try engine.mainMixerNode.tap(onBus: 0, bufferSize: 1024, format: nil) { [weak self] b, _ in
            let l = level(b)
            DispatchQueue.main.async { guard let self else { return }; self.meter.chief = Array(self.meter.chief.dropFirst()) + [self.speaking > 0 ? l : 0]; self.pushVoiceFX() }
        }
        mixerTapped = true
        engine.prepare()
        try engine.start()
    }

    /// A fresh recognition request: after each of your turns, after Chief speaks (its echo is in the old one), after an error.
    func listen() {
        guard !isLive, !micMuted else { return }  // muted: unmuting listens again
        task?.cancel()
        let r = SFSpeechAudioBufferRecognitionRequest()
        r.shouldReportPartialResults = true
        if rec?.supportsOnDeviceRecognition == true { r.requiresOnDeviceRecognition = true }
        lock.lock(); request = r; lock.unlock()
        heard = ""
        task = rec?.recognitionTask(with: r) { [weak self] res, err in DispatchQueue.main.async {
            guard let self, self.on, self.request === r else { return }
            if let res { self.partial(res.bestTranscription.formattedString) }
            guard err != nil || res?.isFinal == true else { return }
            if !self.heard.isEmpty { self.turn() }
            else { DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { if self.on && self.request === r { self.listen() } } }  // e.g. no speech yet
        }}
    }

    func partial(_ t: String) {
        if speaking > 0 {  // Chief is talking: its echo, or you cutting in
            guard vp && bargeIn && (isBargeIn(t, lastSpoken) || voiceCommand(t) != nil) else { return }
            hush()
        }
        heard = t
        endTurn?.cancel()
        if pttOn && holding { return }  // push to talk: release ends your turn, not a mid-sentence pause
        let w = DispatchWorkItem { [weak self] in self?.turn() }
        endTurn = w
        DispatchQueue.main.asyncAfter(deadline: .now() + pause, execute: w)  // ponytail: silence ends your turn; a turn-taking model if it cuts you off
    }

    func turn() {
        endTurn?.cancel()
        let t = heard.trimmingCharacters(in: .whitespacesAndNewlines)
        if pttOn && !holding { heard = "" } else { listen() }  // push to talk on release: setMicMuted(true) follows, don't start a doomed recognizer
        guard !t.isEmpty, let c = core else { return }
        if let cmd = voiceCommand(t) { return run(cmd) }  // "stop" cuts Chief off; it isn't a newer message
        c.newerMessage()  // a newer message (Core.carryOn), even one dwim answers itself
        lastHeard = t
        caption = ""
        if c.files.isEmpty && c.refused.isEmpty && c.reading == 0 && dwimCandidate(t) { return c.dwim(t, source: "voice") { note in c.spoken(t, note: note) } }  // files go to Chief
        c.spoken(t)
    }
    /// The instant card (dwim.py stage): a table, timeline, diff or lifecycle drawn from the snapshot while Chief thinks. It only
    /// replaces the held card or skeleton: anything drawn since it was asked for (Chief's own) wins.
    func instant(_ heard: String) {
        guard on, let c = core, !c.pucks.isEmpty else { return }
        let seq = drawSeq, t0 = Date(), mark = turnMark
        let body = (try? JSONSerialization.data(withJSONObject: ["text": heard, "focus": c.focusName ?? "", "pucks": dwimPucks(dwimScopedPucks(c.pucks, c.scope()))])).map { String(decoding: $0, as: UTF8.self) } ?? "{}"
        var out = ""
        ssh("\(py)/dwim.py stage", stdin: body, onLine: { out += $0 }, onExit: { [weak self] _ in
            guard let self, self.on, seq == self.drawSeq, mark.turn == self.turnNo, !self.shown, !self.chiefDrew,  // this turn's, nothing drawn yet
                  let o = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any], o["kind"] is String else { return }
            self.shown = true; self.instantUp = true; self.put("stage.spec", [o], by: "dwim", mark: mark, extra: ["req_secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000])
            NSLog("dwim: stage %@ in %d ms (dwim.py %@ ms)", o["kind"] as? String ?? "", Int(Date().timeIntervalSince(t0) * 1000), "\(o["ms"] ?? "?")")
        })
    }

    func run(_ cmd: VoiceCmd) {
        switch cmd {
        case .bye: if core?.run == nil { core?.queue.removeAll { $0.spoken } }; stopAll()  // a turn still waiting on its file doesn't go
        case .undo: if let t = core?.latestUndoableToast { core?.undoToast(t.id) } else { core?.spoken("undo") }  // nothing of ours to undo: Chief's
        case .stop, .cancel: core?.cancelPlans()  // a plan may be pending while Chief has a different turn running
            if voiceStopsPending(cmd, chiefRunning: core?.run != nil, pending: core?.toasts.contains(where: { $0.pending }) == true),
               let pending = core?.toasts.last(where: { $0.pending }) { return core!.undoToast(pending.id) }
            hush(); if core?.run == nil { core?.queue.removeAll { $0.spoken } }; core?.stop()  // the answer, or a turn waiting on its file; never what was said during the answer
            turnsGone()
        case .captions(let b): captions = b
        case .reset: hush(); core?.clear()
        case .back: js("stage.back", [])  // the stage's card history, in the page (#208)
        case .forward: js("stage.forward", [])
        }
    }

    // Core's turn, from start to finish

    func began(_ r: Run) {
        said = 0; chiefDrew = false; shown = false; instantUp = false; idleStage = false; boardUp = false; muted = false; ending = false; endStream(); stageOptions = []
        waitWord = waitWords.randomElement()!
        Voice.turnSeq += 1; turnNo = Voice.turnSeq; turnAt = Date(); turnDraws = 0  // per process: each session's Voice shares the trail's `run`
        sweepCalls()
        guard on else { return }
        startStatus(r)
        put("stage.hold", [byline(r, now: Date(), lead: true)], by: "app")  // dissolve into the thinking field (or skeleton with motion off)
        statusUp = true
        pushVoiceFX(force: true, thinking: true)
        if r.spoken { instant(r.question) }
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let self, self.core?.run === r, self.said == 0, self.speaking == 0 else { return }
            self.say(self.waitWord, filler: true)
        }
    }
    /// What the turn is doing (its newest step, its plan), on the strip under the held card, the skeleton or the instant card,
    /// until Chief draws or speaks, or a quiet-time line takes the strip over. Only for a turn began() saw. Not a draw for the trail.
    func status(_ s: String) {
        guard on, turnAt != nil, !chiefDrew, said == 0, speaking == 0, lines.isEmpty, statusShown.isEmpty, core?.run != nil else { return }
        statusSeq += 1; quietSince = Date()  // a quiet-time line on its way doesn't land over this newer one, nor is one re-asked: it's fresh
        statusUp = true; js("stage.status", [s])
    }
    /// The status line's clock for a turn: from its start, or from voice mode starting partway through it. One clock at a time.
    func startStatus(_ r: Run) {
        clearStatus(); statusShown = []; tickGen += 1
        statusTick(r, tickGen)
    }
    /// Every 2 s of a turn: after `statusQuiet` seconds with nothing said, a fresh line on the stage's strip. Never spoken.
    func statusTick(_ r: Run, _ g: Int) {
        guard on, g == tickGen else { return }
        guard core?.run === r, !r.stopping else { if core?.run == nil || r.stopping { clearStatus() }; return }  // cleared, switched away or stopped: no stale line
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.statusTick(r, g) }
        if screenStreaming(r) { return clearStatus() }  // its [screen] detail is streaming: the reply
        // still saying something; the wait word alone doesn't count, so the first line isn't pushed back by it
        if lines.contains(where: { $0 != waitWord }) || (lines.isEmpty && speaking > 0) { quietSince = Date(); return }
        guard !statusAsking, Date().timeIntervalSince(quietSince) >= statusQuiet else { return }
        askStatus(r)
    }
    /// Haiku's line from Chief's activity (the newest step's title without a key, or on an error or a repeat), in place on the strip.
    func askStatus(_ r: Run) {
        statusAsking = true
        let shown = statusShown, seq = statusSeq, activity = statusActivity(r)
        let done = { [weak self] (raw: String?) in
            guard let self else { return }
            self.statusAsking = false
            guard self.on, seq == self.statusSeq, self.core?.run === r, !r.stopping, !screenStreaming(r) else { return }  // it spoke, or the turn ended or stopped, meanwhile
            self.quietSince = Date()  // the next after another quiet stretch, a line or not
            guard let line = raw.flatMap({ statusLine($0, shown: shown) }) ?? statusFallback(r, shown: shown) else { return }
            self.statusShown.append(line); self.statusUp = true
            self.js("stage.status", [line])
        }
        if activity.isEmpty { return done(nil) }
        statusSpec(r.spoken ? String(r.question.prefix(300)) : "", activity, shown: shown, done: done)  // what was said, never a typed paste
    }
    /// Something was said, or the turn or voice mode ended: the strip goes, and the quiet clock starts again.
    func clearStatus() {
        statusSeq += 1; quietSince = Date()
        guard statusUp else { return }
        statusUp = false; js("stage.status", [""])
    }
    func live(_ r: Run) {
        guard on else { return }
        let st = staged(r.live), p = spokenSoFar(st.text)  // the gist only: a [screen] part is shown as it streams, never said
        if let h = st.stage { stage(h, lead: st.text) } else if let o = st.stageOpen { stageEarly(o, lead: st.text) }
        let (ss, to) = sentences(p, from: said)
        said = to
        if !ss.isEmpty || st.screen != nil { clearStatus() }  // the reply is here, said or (after you cut in) not, or its [screen] detail
        ss.forEach { say(forEar($0)) }  // per sentence, so `said` stays an offset into text that only grows
        guard st.stage == nil, st.stageOpen == nil, !chiefDrew || streamed else { return }
        // the [screen] text as it's written, under the gist; before it (or with none), the gist's whole sentences as the lead.
        // The instant card (or a card you picked) stays until Chief's own detail comes: the gist alone says no more than it.
        let md = st.screen.map(streamable) ?? "", lead = st.screen != nil ? st.text : sentences(shownSoFar(st.text), from: 0).said.joined(separator: " ")
        if !md.isEmpty || (!lead.isEmpty && !instantUp) { stream(lead, md) }
    }
    /// A ```stage block still being written (#208): JSON is drawn as soon as it parses as a chart or a card, plain notes stream
    /// as markdown, and HTML waits for its fence to close (a half page could show anything).
    func stageEarly(_ o: String, lead: String) {
        guard !chiefDrew || streamed, o.range(of: #"^[._:-]?[A-Za-z][A-Za-z0-9_-]*$"#, options: .regularExpression) == nil else { return }  // just its label ("json") so far
        if let j = stageJSON(o) {
            if let d = try? JSONSerialization.jsonObject(with: Data(j.utf8)) as? [String: Any], isStageChart(d) || stageCard(o) != nil { stage(o, lead: lead) }
        } else if stageHTML(o) == nil, !streamable(o).isEmpty { stream(lead, streamable(o)) }
    }
    /// The [screen] text to the stage as it's written (#208), under the gist as its lead. The first part goes at once and takes
    /// the stage (the instant card doesn't land on it); later ones are sent at most every `streamEvery` seconds, the newest only.
    func stream(_ gist: String, _ md: String) {
        streamNext = ["lead": plain(splitOptions(gist).0), "md": md, "live": true]; streamLast = streamNext
        let first = !streamed
        if first { took(); streamed = true }
        guard !streamDue else { return }
        streamDue = true
        let g = streamGen
        DispatchQueue.main.asyncAfter(deadline: .now() + (first ? 0 : streamEvery)) { [weak self] in
            guard let self, g == self.streamGen else { return }  // its stream ended meanwhile
            self.streamDue = false
            guard self.on, self.streamed, let o = self.streamNext else { return }
            self.streamNext = nil
            if first { self.put("stage.text", [o], by: "chief", extra: ["live": true]) } else { self.js("stage.text", [o]) }  // the trail: its first part only
        }
    }
    /// The stream is over (its turn ended, failed or a new one began): a send still on its way doesn't land.
    func endStream() { streamed = false; streamNext = nil; streamLast = nil; streamDue = false; streamGen += 1 }
    /// The text block was replaced by a later one (Codex's progress note): a stream ends where it got to, caret gone, and the
    /// turn's own reply draws the stage again, as if the replaced block had drawn nothing.
    func textReset() {
        if streamed, var o = streamLast { o["live"] = false; js("stage.text", [o]) }
        endStream(); chiefDrew = false  // what the replaced block drew doesn't stop the reply drawing its own
    }
    /// The turn's end: say the rest of the gist (the reply before any [screen] line), and show the detail.
    /// With only detail, a short pointer is said, so voice mode never goes silent.
    func finished(_ st: Staged, _ gist: String, detail: String? = nil) {
        defer { chiefDrew = false; instantUp = false; turnAt = nil }  // watch/checkIn turns skip began(); clear so the next turn can draw
        guard on else { return }
        defer {  // after whichever card this turn ends on: the reply's options as buttons under it (#208)
            stageOptions = st.parts.options
            js("stage.options", [stageOptions])  // [] too: no earlier row can outlive this turn
            pushVoiceFX(force: true, thinking: false)
        }
        clearStatus()
        if let h = st.stage { stage(h, lead: gist) } else if let o = st.stageOpen { stage(o, lead: gist) }  // a block never closed: drawn as it stands
        let spoken = gist.isEmpty && detail != nil ? "It's on your screen." : gist, p = spokenSoFar(spoken) + "\n"  // as live() counted `said`
        sentences(p, from: min(said, p.count)).said.forEach { say(forEar($0)) }
        said = 0
        liveReplyDone()
        if st.end && isLive {  // its goodbye was only just handed over: stop once it has said it (or soon, if it never does)
            ending = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 20) { [weak self] in if let self, self.on, self.ending { self.stopAll() } }
        } else if st.end { ending = true; if speaking == 0 && lines.isEmpty { stopAll() } }
        let wasStreaming = streamed
        endStream()
        guard !chiefDrew || wasStreaming else { return }
        if let detail { took(); put("stage.text", [["lead": plain(gist), "md": detail]], by: "chief") }  // a stream ends on the whole text, its caret gone
        else if instantUp { return }  // the instant card (or one you picked) stays: the gist alone says no more
        else { took(); put("stage.text", [["lead": plain(spoken), "md": ""]], by: "chief") }  // no [screen] part: the gist is the card, no second request
    }
    /// Chief's own drawing (a ```stage block, the [screen] text or the gist) takes the stage: the instant card, even on its way, doesn't land.
    func took() { chiefDrew = true; shown = true; instantUp = false; idleStage = false; boardUp = false; drawSeq += 1; clearStatus() }  // Chief's own drawing (a watch turn's too) is the reply: the strip goes, and the board
    /// The turn was stopped or failed: back to listening, saying why (unless you said stop).
    func failed(_ text: String) {
        chiefDrew = false; endStream()
        defer { turnAt = nil }
        guard on else { return }
        clearStatus()
        said = 0
        wait("Listening", plain(text))
        pushVoiceFX(force: true, thinking: false)
        say(forEar(text))
        liveReplyDone()
    }
    /// Chief's own ```stage block: a chart or a catalog card drawn natively, HTML as is, plain notes as markdown (#208: no second
    /// request), and JSON that doesn't parse as what can be read of it. It outranks the [screen] text and the instant card.
    func stage(_ h: String, lead: String = "") {
        guard !chiefDrew || streamed else { return }  // a block that closes after the [screen] text began still outranks it
        endStream(); took()
        let c = stageCall(h, lead: lead); put(c.f, [c.arg], by: c.by)
    }

    // speech

    /// Voice mode has the floor: Chief saying something (queued lines count before they play) or you mid-sentence; Core.carryOn waits.
    /// GPT-Live's `heard` waits for a hand-off that may never come (a cough, a transcript trailing it): 10 s quiet, it stops holding.
    var holdsFloor: Bool {
        on && (speaking > 0 || !lines.isEmpty || awaiting != nil || !liveBuf.isEmpty || (!heard.isEmpty && (!isLive || Date().timeIntervalSince(lastIn) < 10)))
    }
    /// One line to the player: the voice's own audio if there is one, else Apple's.
    /// A filler line (the wait word) is dropped rather than said in Apple's voice when the chosen voice can't make it: one voice per turn.
    func say(_ text: String, filler: Bool = false) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard on, !muted, !t.isEmpty, t.rangeOfCharacter(from: .alphanumerics) != nil else { return }
        lastSpoken = String((lastSpoken + " " + t).suffix(600))
        if !filler { clearStatus() }  // the reply (or anything said) takes over from the status line; the wait word doesn't
        if isLive {  // GPT-Live and Gemini Live acknowledge by themselves (no filler); without a hand-off (a typed message) they can't speak, and Apple's voice doesn't stand in
            guard !filler, let id = readCall else { return }
            liveDrop = false
            if live.api.holdsCalls { queueRead(id, [t]) } else { liveBuf.append(t) }
            return DispatchQueue.main.async { self.flushLive() }  // the lines of one burst (a finished reply) go as one
        }
        lines.append(t)
        if lines.count == 1 { caption = t }
        let g = gen
        guard Speech.shared.kind != "apple" else { return apple(t, g) }
        Speech.shared.q.async { [weak self] in  // serial: lines play in order
            guard let self, self.gen == g else { return }
            let b = Speech.shared.pcm(t)
            if self.voiceConv?.inputFormat != b?.format { self.voiceConv = b.flatMap { AVAudioConverter(from: $0.format, to: self.speechFormat) } }
            guard let b, let out = self.voiceConv.flatMap({ convert(b, $0, self.speechFormat, whole: true) }) else {
                let why = b == nil ? Speech.shared.status : "Couldn't convert the voice's audio"
                return DispatchQueue.main.async { self.fellBack(why); filler ? self.play(nil, end: true, g) : self.apple(t, g) }
            }
            DispatchQueue.main.async { self.fallback = "" }
            self.play(out, end: false, g); self.play(nil, end: true, g)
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
        let u = AVSpeechUtterance(string: t)
        u.voice = Voice.best
        var over = false
        synth.write(u) { [weak self] buf in
            guard let self, let b = buf as? AVAudioPCMBuffer, !over else { return }
            if b.frameLength == 0 { over = true; return self.play(nil, end: true, g) }  // the utterance is over (macOS 26 sends this twice: a second end would drop the next line's caption)
            if self.synthConv?.inputFormat != b.format { self.synthConv = AVAudioConverter(from: b.format, to: self.speechFormat) }
            self.synthConv.flatMap { convert(b, $0, self.speechFormat) }.map { self.play($0, end: false, g) }
        }
    }
    /// end: a silent frame marks the line's end in the player. Always touches AVAudioEngine/player on the main thread.
    func play(_ buf: AVAudioPCMBuffer?, end: Bool, _ g: Int) {
        let work = {
            guard self.gen == g, self.on, self.engine.attachedNodes.contains(self.player) else { return }
            var out = buf
            if end { out = AVAudioPCMBuffer(pcmFormat: self.speechFormat, frameCapacity: 1); out?.frameLength = 1 }
            guard let out else { return }
            self.speaking += 1
            self.player.scheduleBuffer(out, completionCallbackType: .dataPlayedBack) { _ in DispatchQueue.main.async {
                guard self.gen == g else { return }
                self.speaking = max(0, self.speaking - 1)
                if end { if !self.lines.isEmpty { self.lines.removeFirst() }; self.caption = self.lines.first ?? self.caption }
                if self.speaking == 0 && self.lines.isEmpty && self.on { self.ending ? self.stopAll() : self.listen() }  // Chief's echo is in that request
            }}
            if !self.player.isPlaying && self.engine.isRunning { try? self.player.start() }  // play() raises on a stopped engine
        }
        if Thread.isMainThread { work() } else { DispatchQueue.main.async(execute: work) }
    }
    /// Stop talking (you cut in, or said stop); the turn itself goes on.
    func hush() {
        gen += 1; muted = true
        if isLive { liveDrop = true; dropReads() }
        synth.stopSpeaking(at: .immediate)
        player.stop()
        speaking = 0; lines = []
    }

    // GPT-Live and Gemini Live

    func openLive() {
        toldLive = []; newCaption = true; quietFor = 0; forgetCalls(); lastResume = .distantPast
        let api = live.api
        if api.kind == "live", let known = cachedOpenAIKey() { return finishOpenLive(known) }
        let g = startGen
        wait("Connecting", "Starting a \(api.name) session…")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let key = api.key()  // may wait on the login shell
            DispatchQueue.main.async {
                guard let self, self.on, self.isLive, self.startGen == g else { return }
                self.finishOpenLive(key)
            }
        }
    }
    private func finishOpenLive(_ key: String?) {
        let api = live.api
        guard let key else { return liveFailed("needs the \(api.keyName) key: Settings → Chat & voice → \(api.keyName) key, or export \(api.env.name) and relaunch") }
        wait("Connecting", "Starting a \(api.name) session…")
        live.open(key) { [weak self] e in self?.onLive(e) }
    }
    func onLive(_ e: LiveEvent) {
        guard on, isLive else { return }
        switch e {
        case .started: if !liveUp { liveUp = true; listening() }  // a resumed connection is the same conversation
        case .heard where micMuted: break  // still transcribing what it got before the mute: not your turn any more
        case .heard(let d): heard = heard.isEmpty ? String(d.drop { $0.isWhitespace }) : heard + d; lastIn = Date()
        case .said(let d):
            if let c = awaiting { liveSaid += d; if c.isEmpty || cueHeard(c, liveSaid) { awaiting = nil; flushLive(); moveIfIdle() } }  // its transcript can trail the turn's end
            guard !liveDrop else { return }
            if newCaption { caption = ""; newCaption = false }
            caption = String(liveCaption(caption.isEmpty ? String(d.drop { $0.isWhitespace }) : caption + d).suffix(240))
        case .audio(let d): liveAudio(d)
        case .delegated(let id): handOffSoon(id)
        case .asked(let id, _): asking.insert(id); handOffSoon(id)  // open from now: a move waits for it
        case .cancelled(let id):  // Google closed it: nothing more goes to it, and what you said for it isn't your next turn's
            if asking.remove(id) != nil, asking.isEmpty { heard = "" }  // a twin call for the same words still takes them
            calls.remove(id); reads.removeAll { $0.call == id }
            if awaiting != nil, awaitCall == id { awaiting = nil; flushLive() }  // it won't say the batch it was waiting to begin
            moveIfIdle()
        case .interrupted: if speaking > 0 { player.stop(); liveAudioSeq += 1; speaking = 0; newCaption = true }  // you cut in: what's queued isn't played
        case .turnDone: liveTurnDone()
        case .goAway:
            liveMoving = true; moveIfIdle()
        case .failed(let code, let m):
            liveLog.error("\(self.live.api.name, privacy: .public): \(code, privacy: .public) \(m, privacy: .public)")
            guard liveUp else { return liveFailed("refused the session: \(m)") }  // e.g. a voice it doesn't have
            if toldLive.insert(code).inserted { core?.msgs.append(Msg(.note, "\(live.api.name): \(m)")) }
        case .closed(let why):
            // Gemini Live: told it would end, or dropped (a network blip, a server restart): the same conversation on a new connection,
            // unless that's what just closed. ponytail: calls die with their connection: what Chief still has to say stays on the stage, unsaid
            if live.resumable && Date().timeIntervalSince(lastResume) > 60 {  // twice in a minute (a new one that never came up too): not a blip, say why
                if !calls.isEmpty { core?.msgs.append(Msg(.note, "\(live.api.name) reconnected. Answers to what you asked before show here but aren't read aloud.")) }
                forgetCalls(); liveTurnDone()  // what it was saying plays out; then you're heard again
                lastResume = Date()
                return live.resume()
            }
            liveFailed(why == "close_requested" ? "closed the session" : why == "expired" ? "ended the session (it ran out of time)" : why)
        case .resumable: if calls.isEmpty && asking.isEmpty && awaiting == nil { handleFresh = true; moveIfIdle() }  // not one that came in behind a reading it hasn't begun
        case .other: break
        }
    }
    /// Its transcript of your turn can trail the hand-off a little (Gemini Live's call can come first: it waits up to 1.2 s for your words).
    /// A call that came with your words already heard (`took`: heardTakes then) whose words another call took is its twin: it closes
    /// (waiting on, it would take the start of your next sentence).
    private func handOffSoon(_ id: String, tries: Int = 1, since: (gen: Int, mutes: Int, muted: Bool, took: Int?)? = nil) {
        // as it was when the call came: a mute since then makes it the muted turn's
        let s = since ?? (startGen, mutes, micMuted, heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : heardTakes)
        DispatchQueue.main.asyncAfter(deadline: .now() + handOffDelay) { [weak self] in
            guard let self, self.startGen == s.gen else { return }
            if let w = s.took, self.heardTakes != w, self.asking.contains(id) { return self.endCall(id) }
            if tries < 3, self.heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, self.asking.contains(id) {
                return self.handOffSoon(id, tries: tries + 1, since: s)
            }
            self.handOff(id, dropped: s.muted || self.mutes != s.mutes)
        }
    }
    /// The voice handed your turn off: Chief gets it (or voice mode does, for a command), and Chief's answer is read under this hand-off.
    /// A hand-off while muted, or one that came while muted or before a mute (`dropped`), is the muted turn's: it changes nothing,
    /// so what you've said since unmuting stays for your next turn's hand-off. Only what you said goes to Chief, never the words
    /// Gemini Live put in its call (they can echo what it read out). A call that won't get Chief's answer is closed with nothing said;
    /// one Google closed (or that went with its connection) meanwhile is left alone.
    func handOff(_ id: String, dropped: Bool = false) {
        guard on, isLive, let c = core else { return }
        let holds = live.api.holdsCalls
        guard !holds || asking.contains(id) else { return }
        guard !micMuted, !dropped else { return endCall(id) }
        let t = heard.trimmingCharacters(in: .whitespacesAndNewlines)
        heard = ""; heardTakes += 1; delegation = id; liveDrop = false
        guard !t.isEmpty else { return endCall(id) }
        // Gemini Live: "undo" with nothing of ours to undo is Chief's, read under this call (GPT-Live's run(.undo) asks Chief itself)
        let cmd = voiceCommand(t)
        if let cmd, cmd != .undo || c.latestUndoableToast != nil || !holds { endCall(id); return run(cmd) }
        if c.run != nil, cmd == nil {  // a new request mid-answer: the rest of the old one goes unsaid (spoken() queues the new one), and its call closes ("undo" waits its turn, as GPT-Live's does)
            muted = true
            if holds { dropReads() } else { liveBuf = [] }
            if let old = c.run?.handOff { endCall(old) }
        } else if holds, cmd == nil, !reads.isEmpty { dropReads() }  // a finished answer's lines still waiting go unsaid too (GPT-Live's go under the new hand-off)
        if holds { asking.remove(id); calls.insert(id) }
        lastHeard = t
        c.spoken(t, call: holds ? id : nil)
    }
    /// The hand-off Chief's lines go out under now: GPT-Live's latest; Gemini Live's, the running turn's own call while it's open.
    var readCall: String? {
        guard live.api.holdsCalls else { return delegation }
        return core?.run?.handOff.flatMap { calls.contains($0) ? $0 : nil }
    }
    /// Gemini Live: a line (or a reply's end) to read under `id`, after everything before it.
    private func queueRead(_ id: String, _ lines: [String], over: Bool = false) {
        if let r = reads.last, r.call == id, !r.over {
            reads[reads.count - 1].lines += lines
            reads[reads.count - 1].over = over
        } else { reads.append((id, lines, over)) }
    }
    /// Nothing still waiting is read (as GPT-Live drops its lines mid-answer): Gemini Live's replies that are over close their calls;
    /// a running one's closes at its end.
    private func dropReads() {
        let done = reads.filter(\.over).map(\.call)
        liveBuf = []; awaiting = nil; reads = []
        done.forEach { endCall($0) }
    }
    /// Gemini Live: closes a call nothing more will answer (it said nothing back). `move`: a connection that's ending may go now.
    func endCall(_ id: String, move: Bool = true) {
        guard let done = live.api.done, calls.remove(id) != nil || asking.remove(id) != nil else { return }
        live.send(done(id))
        if move { moveIfIdle() }
    }
    /// Clear or a project switch: a call still waiting for your words isn't the new conversation's (it closes), nor are the words.
    /// GPT-Live and Gemini Live only: Apple's speech keeps its half-heard turn, as before.
    func dropPending() { guard isLive else { return }; asking.forEach { endCall($0, move: false) }; heard = "" }
    /// Turns went without an answer (Clear, a project switch, "stop"): their calls close now, and a move that waited on them can go.
    /// A cleared turn's lines still waiting are its last: they close its call.
    func turnsGone() {
        reads.indices.forEach { reads[$0].over = true }  // they're all the gone turns' ("stop" dropped them already)
        sweepCalls(); moveIfIdle()
    }
    /// Gemini Live: calls whose turn is gone (cleared from the queue, or its run ended without a reply) are closed: nothing will answer them.
    func sweepCalls() {
        guard live.api.holdsCalls, let c = core else { return }
        let alive = Set(c.queue.compactMap(\.call) + reads.map(\.call) + [c.run?.handOff].compactMap { $0 })
        calls.subtracting(alive).forEach { endCall($0, move: false) }
    }
    /// The connection's gone, or voice mode is: its calls go with it, and so does whatever was waiting to be read or handed off.
    private func forgetCalls() { calls = []; asking = []; reads = []; liveBuf = []; awaiting = nil; liveMoving = false; heard = ""; handleFresh = true }
    /// The reply is over: Gemini Live's last lines close its call (or, with none left, an empty response does). Only a turn that
    /// answers a call: core.run is still the run that's ending.
    func liveReplyDone() {
        guard isLive, live.api.holdsCalls, let id = readCall else { return }
        queueRead(id, [], over: true)
        DispatchQueue.main.async { [weak self] in self?.flushLive() }  // after say()'s own flush of the reply's last lines
    }
    /// Hand over the waiting lines, unless it hasn't begun the last ones (then once it has, or after 8 s). Gemini Live: in order,
    /// each under its own call; a reply that's over closes its call (with its last lines, or with nothing said); lines for a call
    /// that's closed meanwhile go nowhere.
    func flushLive() {
        guard on, isLive, awaiting == nil else { return }
        guard live.api.holdsCalls else {
            guard let d = delegation, !liveBuf.isEmpty else { return }
            defer { liveBuf = [] }
            return send(liveBuf.joined(separator: " "), under: d, last: false)
        }
        while !reads.isEmpty {
            let r = reads.removeFirst()
            guard calls.contains(r.call) else { continue }
            if r.lines.isEmpty { endCall(r.call); continue }  // only a reply's end is queued with no lines
            return send(r.lines.joined(separator: " "), under: r.call, last: r.over)
        }
    }
    private func send(_ text: String, under d: String, last: Bool) {
        awaiting = liveCue(text) ?? (live.api.holdsCalls ? "" : nil); awaitCall = d; liveSaid = ""; liveSeq += 1; handleFresh = false  // Gemini Live: numbers only wait for any of its speech (ponytail: the batch before's trailing transcript counts; GPT-Live's don't wait at all)
        live.send(live.api.read(d, text, last))
        if last { calls.remove(d) }
        let n = liveSeq
        DispatchQueue.main.asyncAfter(deadline: .now() + 8) { [weak self] in if let self, self.liveSeq == n, self.awaiting != nil { self.awaiting = nil; self.flushLive(); self.moveIfIdle() } }
    }
    /// Its audio: GPT-Live's streams all the time, silence between turns; Gemini Live's only while it speaks.
    /// Play from the first loud piece until 0.8 s of quiet or (Gemini Live) the turn's end has played.
    func liveAudio(_ d: Data) {
        quietFor = audible(d) ? 0 : quietFor + Double(d.count) / 48000
        guard !liveDrop, on, engine.attachedNodes.contains(player) else { if speaking > 0 { speaking = 0; newCaption = true }; return }
        if speaking == 0 {
            guard quietFor == 0 else { return }
            speaking = 1
            let cushion = AVAudioPCMBuffer(pcmFormat: speechFormat, frameCapacity: 2646)!  // 120 ms of silence: room for network jitter
            cushion.frameLength = 2646
            player.scheduleBuffer(cushion)
        }
        liveAudioSeq += 1
        if liveOut == nil { liveOut = AVAudioConverter(from: Speech.shared.fmt, to: speechFormat) }  // both speak 24 kHz 16-bit mono
        if let b = Speech.shared.buffer(d), let c = liveOut, let out = convert(b, c, speechFormat) { player.scheduleBuffer(out) }
        if !player.isPlaying && engine.isRunning { try? player.start() }
        if quietFor > 0.8 && !live.api.holdsCalls { quiet() }  // Gemini Live's pauses are inside its turn: its end is turnComplete
    }
    private func quiet() {
        speaking = 0; newCaption = true
        if ending && awaiting == nil && liveBuf.isEmpty && reads.isEmpty { return stopAll() }  // it has said the goodbye, not just its own "okay"
        moveIfIdle()
    }
    /// Gemini Live's turn is over: speaking ends 0.5 s after what it sent has played (the room's echo, for the mic's gate without
    /// echo cancellation, as GPT-Live's 0.8 s of quiet covers it), unless more came meanwhile.
    func liveTurnDone() {
        guard speaking > 0, engine.attachedNodes.contains(player) else { return moveIfIdle() }
        let n = liveAudioSeq, mark = AVAudioPCMBuffer(pcmFormat: speechFormat, frameCapacity: 1)!
        mark.frameLength = 1
        player.scheduleBuffer(mark, completionCallbackType: .dataPlayedBack) { [weak self] _ in DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            guard let self, self.on, self.liveAudioSeq == n, self.speaking > 0 else { return }
            self.quiet()
        }}
    }
    /// Gemini Live said its connection ends soon: move to a new one (the same conversation, by its handle) between turns, with no
    /// call open and, once something was read, a handle from after it (a session can't resume while a call is open: it would go back
    /// to before the call), waiting up to handleWait for one; and not while you're talking (up to inPause after your last words).
    func moveIfIdle() {
        guard liveMoving else { return }
        sweepCalls()
        guard calls.isEmpty, asking.isEmpty, speaking == 0, awaiting == nil, live.resumable else { return }  // its last lines read first (their turn's end moves it)
        guard handleFresh else {  // only the handle missing: wait a while for one from after the latest reading, then go with the one it has
            let g = startGen, n = liveSeq
            return DispatchQueue.main.asyncAfter(deadline: .now() + handleWait) { [weak self] in
                guard let self, self.startGen == g, self.liveSeq == n, self.liveMoving, !self.handleFresh, self.calls.isEmpty, self.asking.isEmpty else { return }  // a call since: its close waits anew
                self.handleFresh = true; self.moveIfIdle()
            }
        }
        // you're talking, or its call for what you said hasn't come: not yet (the rest of your turn would go with the old connection).
        // ponytail: only its transcript tells, so the half-second before your first words can still go; words with no call wait inPause
        let talking = lastIn.addingTimeInterval(inPause).timeIntervalSinceNow
        if !heard.isEmpty, talking > 0 {
            let g = startGen
            return DispatchQueue.main.asyncAfter(deadline: .now() + talking) { [weak self] in if let self, self.startGen == g { self.moveIfIdle() } }
        }
        liveMoving = false
        live.resume()
    }
    /// The voice can't go on: say why and end voice mode (no other voice takes over, so two never talk at once).
    func liveFailed(_ why: String) {
        guard on else { return }
        let n = live.api.name
        core?.msgs.append(Msg(.note, "Voice mode stopped: \(n) \(why). Settings → Chat & voice → \(n) voice → ▶ checks it."))
        stopAll()
    }

    func toggleMic() { setMicMuted(!micMuted) }

    /// Push to talk (#14), kept in `ud`: the mic stays muted until you hold the stage's talk button or the hold key (Space, or
    /// `pttKey`'s key code) with no text field focused; letting go sends what it heard. Apple's speech only: GPT-Live takes turns
    /// on its own, and what it transcribes after a mute is dropped, so there it stays open mic.
    @Published var ptt = ud.bool(forKey: "voicePTT") {
        didSet {
            guard ptt != oldValue else { return }; ud.set(ptt, forKey: "voicePTT"); holding = false; pttGen += 1; if on && !isLive { setMicMuted(ptt) }
            if !Voice.spreading { Diag.event("voice", ["ptt": ptt]) }  // once per change, not once per window
            spread(\.ptt)
        }
    }
    @Published private(set) var holding = false
    var pttOn: Bool { ptt && !isLive }
    static var pttKey: Int { (ud.object(forKey: "pttKey") as? Int).flatMap { (0..<128).contains($0) ? $0 : nil } ?? kVK_Space }
    /// How long the mic keeps listening after you let go, so the last word's recognition lands before the turn goes.
    static let pttTail = 0.35
    private var pttGen = 0
    func pttDown() {
        guard on, pttOn, !holding else { return }
        holding = true; pttGen += 1
        if speaking > 0 { hush() }  // holding to talk cuts Chief off, as talking over it would
        setMicMuted(false)
    }
    func pttUp() {
        guard holding else { return }
        holding = false
        let g = pttGen
        DispatchQueue.main.asyncAfter(deadline: .now() + Voice.pttTail) { [weak self] in
            guard let self, g == self.pttGen, !self.holding, self.on, self.pttOn else { return }  // held again meanwhile: that hold owns it
            if !self.heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { self.turn() }
            self.setMicMuted(true)
        }
    }
    /// The stage's quick-type bar (#14): a branch name, an MR number or a pasted stack trace goes to Chief as your next turn,
    /// as if said, without leaving voice mode. Commands ("stop", "go back") work typed too.
    func typed(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard on, !t.isEmpty, let c = core else { return }
        if let cmd = voiceCommand(t) { return run(cmd) }
        if speaking > 0 { hush() }  // a new typed turn cuts Chief off, as talking or holding to talk does
        lastHeard = t; caption = ""
        c.spoken(t)
        Diag.event("voice", ["typed": true])
    }
    /// Mutes or unmutes the mic, only while voice mode is on (unmuting always works). Muting cuts the tap off first, then drops the
    /// recognition request and the half-heard turn with it, so nothing said while muted is transcribed or sent.
    func setMicMuted(_ m: Bool) {
        guard m != micMuted, on || !m else { return }
        if m && holding { holding = false; pttGen += 1 }
        lock.lock(); micOff = m; if m { request = nil }; lock.unlock()
        micMuted = m
        live.mute(m)
        Diag.event("voice", ["mic_muted": m])
        if m {
            mutes += 1
            endTurn?.cancel(); task?.cancel(); task = nil
            heard = ""
            meter.you = meter.you.map { _ in 0 }
        } else if on { listen() }
        pushVoiceFX(force: true)
    }

    /// Never started (or long since stopped): nothing for stopAll to stop. It touches engine.inputNode, which on a Mac that hasn't
    /// granted the microphone asks for it (or, with nobody to answer, blocks): closing a window that never used voice mustn't.
    var idle: Bool { !on && !starting && !ending && !vp && !engine.isRunning }
    func stopAll() {
        startGen += 1; starting = false  // and any start still retrying
        holding = false; pttGen += 1
        hush(); clearStatus(); endStream(); instantUp = false  // a send still on its way doesn't land on the next voice mode's stage
        voiceFxState = ""; voiceFxEnergy = -1
        if stageWebLoaded && stageNav?.ready == true { stageWeb.callJS("stage.voice", ["off", 0]) }
        live.close(); liveUp = false; delegation = nil; liveOut = nil; forgetCalls()
        endTurn?.cancel()
        task?.cancel(); task = nil
        lock.lock(); request = nil; micOff = false; lock.unlock()
        micMuted = false; live.mute(false)
        engine.stop()
        if inputTapped { engine.inputNode.removeTap(onBus: 0); inputTapped = false }
        if mixerTapped { engine.mainMixerNode.removeTap(onBus: 0); mixerTapped = false }
        if vp { try? engine.inputNode.setVoiceProcessingEnabled(false); vp = false }
        if pinned { staleEngine = true }  // the next start gets a new engine, on the defaults unless something's picked then
        on = false; transcript = false; ending = false
        heard = ""; caption = ""
        meter.you = meter.you.map { _ in 0 }; meter.chief = meter.chief.map { _ in 0 }
        LivePreview.shared.voiceModeEnded()
    }
}

/// Voice mode's reactive-field state and clamped RMS energy (rounded to 2 decimals) for stage.html's `stage.voice(state, energy)`.
func voiceFXPayload(speaking: Bool, thinking: Bool, micMuted: Bool, youLevel: Double, chiefLevel: Double) -> (state: String, energy: Double) {
    let state = speaking ? "speak" : thinking ? "think" : micMuted ? "muted" : "listen"
    let raw = state == "speak" ? chiefLevel : state == "listen" ? youLevel : 0
    let energy = (max(0, min(1, raw.isFinite ? raw : 0)) * 100).rounded() / 100
    return (state, energy)
}

/// Voice mode's claim on the mic, posted to every Greenlight on this Mac as it starts.
let voiceClaim = Notification.Name("dev.greenlight.voice.claim")
/// Whether this app's voice mode gives way to another's claim: the later start keeps it (the pid breaks a tie), so one shortcut press
/// that starts two apps leaves exactly one on.
func voiceYields(mine: (at: Double, pid: Int), theirs: (at: Double, pid: Int)) -> Bool { theirs.pid != mine.pid && (theirs.at, theirs.pid) > (mine.at, mine.pid) }

/// Output format for `mainMixerNode -> outputNode` under voice processing: matches `inputRate` while preserving the output
/// channel count/layout, so AUVoiceProcessor doesn't fail with -10875 on mixed-rate devices (e.g. 48 kHz mic + 44.1 kHz headphones).
func matchedVoiceOutputFormat(inputRate: Double, outputFormat: AVAudioFormat) -> AVAudioFormat? {
    guard inputRate > 0, outputFormat.channelCount > 0 else { return nil }
    if outputFormat.channelCount <= 2 {
        return AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: outputFormat.channelCount)
    }
    if let layout = outputFormat.channelLayout {
        return AVAudioFormat(standardFormatWithSampleRate: inputRate, channelLayout: layout)
    }
    return AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: 2)
}

/// A voice better than AVSpeechSynthesizer: Kokoro on this Mac (app/kokoro.py under uv) or ElevenLabs Flash.
/// pcm() blocks, on q; nil means Apple's voice says that line (not ready yet, no key, a failure).
final class Speech {
    static let shared = Speech()
    static let kinds = [("apple", "Apple"), ("kokoro", "Kokoro (on this Mac)"), ("eleven", "ElevenLabs Flash"), ("live", "OpenAI GPT-Live 1.1"), ("gemini", "Google Gemini 4 Live")]
    init() { Speech.switchToLive(ud) }
    static let kokoroVoices = ["af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_michael", "am_fenrir", "am_puck", "bf_emma", "bm_george", "bm_fable"]
    let q = DispatchQueue(label: "speech"), fmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24000, channels: 1, interleaved: true)!
    var kind: String { ud.string(forKey: "speech") ?? "apple" }
    var kokoroVoice: String { ud.string(forKey: "kokoroVoice") ?? "af_heart" }
    var elevenVoice: String { ud.string(forKey: "elevenVoice").flatMap { $0.isEmpty ? nil : $0 } ?? "EXAVITQu4vr4xnSDxMaL" }  // "Sarah", a premade voice
    var proc: Process?, kin: FileHandle?, kout: FileHandle?
    var ready = false  // Kokoro has loaded (the first start installs ~1 GB through uv)
    var status = ""  // why the last line wasn't in the chosen voice, "" when it was; set on q
    /// A failure that won't fix itself (no key, the key refused, no such voice, no credits): later lines skip ElevenLabs,
    /// instead of each waiting on the same error, until warm() (voice mode starting, a new key, voice or engine).
    var stuck: String?

    func pcm(_ text: String) -> AVAudioPCMBuffer? { data(text).flatMap(buffer) }
    func data(_ text: String) -> Data? {
        switch kind {
        case "kokoro": if ready { return kokoro(text) }; if status.isEmpty { status = "Kokoro is still loading" }; return nil
        case "eleven": return eleven(text)
        case "live", "gemini": status = "\(LiveAPI.of(kind)!.name) starts with voice mode: turn voice mode off and on"; return nil  // picked mid-conversation
        default: return nil
        }
    }
    func buffer(_ d: Data) -> AVAudioPCMBuffer? {
        guard d.count > 1, let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(d.count / 2)) else { return nil }
        b.frameLength = b.frameCapacity
        d.withUnsafeBytes { _ = memcpy(b.int16ChannelData![0], $0.baseAddress!, Int(b.frameLength) * 2) }
        return b
    }

    func eleven(_ text: String) -> Data? {
        if let stuck { status = stuck; return nil }
        let fail = { (why: String, hard: Bool) -> Data? in
            NSLog("ElevenLabs: %@", why)
            self.status = why; if hard { self.stuck = why }
            return nil
        }
        guard let key = keychain("elevenlabs"), !key.isEmpty else {
            return fail("No ElevenLabs key, or the Keychain didn't let Greenlight read it: Set key… again", true)
        }
        let id = elevenVoice.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        guard var u = URLComponents(string: "https://api.elevenlabs.io/v1/text-to-speech/\(id)") else { return fail("ElevenLabs voice ID “\(elevenVoice)” isn't valid", true) }
        u.queryItems = [URLQueryItem(name: "output_format", value: "pcm_24000")]
        var r = URLRequest(url: u.url!, timeoutInterval: 10)
        r.httpMethod = "POST"
        r.setValue(key, forHTTPHeaderField: "xi-api-key")
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.httpBody = try? JSONSerialization.data(withJSONObject: ["text": text, "model_id": "eleven_flash_v2_5"])
        var got: Data?, code = 0, body: Data?, err: Error?
        let sem = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: r) { d, resp, e in
            code = (resp as? HTTPURLResponse)?.statusCode ?? 0; body = d; err = e
            if code == 200, let d, d.count > 1 { got = d }
            sem.signal()
        }.resume()
        sem.wait()
        if got != nil { status = ""; return got }
        let (why, hard) = Speech.elevenWhy(code, body, err, voice: elevenVoice)
        return fail(why, hard)
    }
    /// ElevenLabs' failure in words, and whether it is hard (retrying the next line would only fail again).
    static func elevenWhy(_ code: Int, _ body: Data?, _ err: Error?, voice: String) -> (String, Bool) {
        if let e = err as? URLError {
            return (e.code == .timedOut ? "ElevenLabs didn't answer in time" : "Can't reach ElevenLabs (\(e.localizedDescription)); a firewall like Little Snitch may be blocking api.elevenlabs.io", false)
        }
        let j = body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        let detail = j?["detail"] as? [String: Any]
        let said = ((detail?["message"] as? String) ?? (j?["detail"] as? String) ?? body.flatMap { String(data: $0, encoding: .utf8) } ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines).prefix(160)
        let tail = said.isEmpty ? "" : ": \(said)"
        switch code {
        case 401: return ("ElevenLabs refused the key (401\(tail))", true)
        case 402: return ("ElevenLabs needs a paid plan or more credits (402\(tail))", true)
        case 404: return ("ElevenLabs has no voice “\(voice)” (404\(tail))", true)
        case 429: return ("ElevenLabs is busy or over its rate limit (429\(tail))", false)
        case 200: return ("ElevenLabs sent no audio", false)
        case 0: return ("ElevenLabs didn't answer", false)
        default: return ("ElevenLabs failed (\(code)\(tail))", code >= 400 && code < 500)
        }
    }

    /// Settings' Test: one line in the chosen voice, played now (voice mode needn't be on). done(nil) when it played, else why.
    var tester: AVAudioPlayer?
    func test(_ line: String, _ done: @escaping (String?) -> Void) {
        q.async {
            self.stuck = nil; self.status = ""
            let d = self.data(line), errStatus = self.status
            DispatchQueue.main.async {
                guard let d else { return done(errStatus.isEmpty ? "No audio" : errStatus) }
                self.tester = try? AVAudioPlayer(data: wav(d, rate: 24000))
                if AudioPick.output.connected != nil { self.tester?.currentDevice = AudioPick.output.uid }  // Settings' speakers, while connected
                done(self.tester?.play() == true ? nil : "Got audio but couldn't play it")
            }
        }
    }

    private func readExact(_ fh: FileHandle, count: Int) throws -> Data {
        var out = Data()
        out.reserveCapacity(count)
        while out.count < count {
            guard let chunk = try fh.read(upToCount: count - out.count), !chunk.isEmpty else {
                throw CocoaError(.fileReadUnknown)
            }
            out.append(chunk)
        }
        return out
    }

    private func kokoroRead(_ text: String, kin: FileHandle, kout: FileHandle, voice: String) throws -> Data? {
        guard let line = try? JSONSerialization.data(withJSONObject: ["text": text, "voice": voice]) else { return nil }
        try kin.write(contentsOf: line + Data("\n".utf8))
        let n = try readExact(kout, count: 4)
        let len = n.withUnsafeBytes { Int(UInt32(littleEndian: $0.loadUnaligned(as: UInt32.self))) }
        guard len <= 32 << 20 else { throw CocoaError(.fileReadUnknown) }
        return len == 0 ? nil : try readExact(kout, count: len)
    }

    func kokoro(_ text: String) -> Data? {
        guard let kin, let kout else { return nil }
        let p = proc
        do {
            return try kokoroRead(text, kin: kin, kout: kout, voice: kokoroVoice)
        } catch {  // it died: restart it once it had been working (a failed start stays failed, no respawn loop)
            let was = ready
            if proc === p { ready = false; status = was ? "Kokoro stopped, restarting" : "Kokoro didn't start"; proc?.terminate(); proc = nil; self.kin = nil; self.kout = nil }
            if was { warm() }
            return nil
        }
    }

    /// Start Kokoro if it's the voice (at launch, on picking it, and as voice mode starts); a warm-up line loads the model before the first real one.
    /// It also clears a stuck ElevenLabs failure: you may have fixed it (a new key, voice ID or plan).
    func warm() {
        q.async {
            if self.stuck != nil { self.stuck = nil; self.status = "" }
            let k = self.kind
            if let a = LiveAPI.of(k) { _ = a.key(); return }
            if k == "eleven" { _ = keychain("elevenlabs"); return }  // any Keychain prompt at launch, not with the first line
            guard k == "kokoro", self.proc == nil else { return }
            let uv = ["/opt/homebrew/bin/uv", "/usr/local/bin/uv", NSHomeDirectory() + "/.local/bin/uv"].first { FileManager.default.isExecutableFile(atPath: $0) }
            guard let uv, let script = Bundle.main.path(forResource: "kokoro", ofType: "py") else { self.status = "Kokoro needs uv (brew install uv)"; return }
            let p = Process(), i = Pipe(), o = Pipe()
            p.executableURL = URL(fileURLWithPath: uv)
            p.arguments = ["run", "-q", script]
            p.standardInput = i; p.standardOutput = o
            let log = NSHomeDirectory() + "/Library/Logs/Greenlight-kokoro.log"
            FileManager.default.createFile(atPath: log, contents: nil)
            p.standardError = FileHandle(forWritingAtPath: log)
            self.status = "Kokoro is loading (the first time downloads about 1 GB)"
            do { try p.run() } catch { self.status = "Kokoro: \(error.localizedDescription)"; return }
            let wIn = i.fileHandleForWriting, wOut = o.fileHandleForReading, v = self.kokoroVoice
            self.proc = p; self.kin = wIn; self.kout = wOut
            DispatchQueue.global().async {
                let ok = (try? self.kokoroRead("Ready.", kin: wIn, kout: wOut, voice: v)) != nil
                self.q.async {
                    guard self.proc === p else { return }
                    self.ready = ok
                    self.status = ok ? "" : "Kokoro didn't start"
                    if !ok { self.proc?.terminate(); self.proc = nil; self.kin = nil; self.kout = nil }
                }
            }
        }
    }
    func stop() {
        q.async { self.proc?.terminate(); self.proc = nil; self.kin = nil; self.kout = nil; self.ready = false }
    }

    /// Once, ElevenLabs users move to GPT-Live (what they asked for); picking ElevenLabs again afterwards sticks.
    static func switchToLive(_ d: UserDefaults) {
        guard !d.bool(forKey: "liveSwitched") else { return }
        if d.string(forKey: "speech") == "eleven" { d.set("live", forKey: "speech") }
        d.set(true, forKey: "liveSwitched")
    }
}

// MARK: GPT-Live: OpenAI's full-duplex voice model holds voice mode's conversation; Chief does the work
//
// gpt-live-1.1 (wss://api.openai.com/v1/live/sessions) isn't a text-to-speech service: it speaks only in a conversation, after it hears
// you. So in this mode it gets the mic (voice-processed, so its own voice is cancelled out), takes the turns, and hands each request
// off (a delegation); Greenlight sends your words to Chief and gives Chief's sentences back under that hand-off to be read exactly.
// Measured 2026-11-20: text with no hand-off is refused ("Missing required parameter: 'delegation_id'"), lines appended while it
// speaks queue in order, and its audio is a continuous 24 kHz stream with silence between turns (no "done speaking" event).

/// What a GPT-Live server event means to voice mode (Gemini Live's: geminiEvents).
enum LiveEvent: Equatable {
    case started, heard(String), said(String), audio(Data), delegated(String), closed(String), failed(String, String), other
    /// Gemini Live's own: a hand-off with what it heard asked, its speech cut off, its turn over, a handle to resume with, a warning that the connection ends soon
    case asked(String, String), interrupted, turnDone, resumable(String), goAway
    case cancelled(String)  // Google closed a hand-off itself
}
func liveEvent(_ d: Data) -> LiveEvent {
    guard let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any], let t = j["type"] as? String else { return .other }
    switch t {
    case "session.started": return .started
    case "session.input_transcript.delta": return .heard(j["delta"] as? String ?? "")
    case "session.output_transcript.delta": return .said(j["delta"] as? String ?? "")
    case "session.output_audio.delta": return (j["delta"] as? String).flatMap { Data(base64Encoded: $0) }.map { .audio($0) } ?? .other
    case "session.delegation.created": return ((j["delegation"] as? [String: Any])?["id"] as? String).map { .delegated($0) } ?? .other
    case "session.closed": return .closed(j["reason"] as? String ?? "")
    case "error": let e = j["error"] as? [String: Any]; return .failed(e?["code"] as? String ?? "", e?["message"] as? String ?? "")
    default: return .other
    }
}
let liveRule = "You are the voice of Chief, an assistant whose answers come from a backend that can see the user's work. "
    + "Delegate every request the user makes to the backend, including small talk, goodbyes, and asking you to stop or to reset: "
    + "never answer from your own knowledge. While you wait, at most a few words of acknowledgement. "
    + "When given text in <say> tags, read it aloud exactly, word for word, with nothing added, then stop. Stop speaking when the user interrupts."
func liveStart(voice: String, instructions: String = liveRule) -> [String: Any] {
    ["type": "session.start", "session": ["model": LiveAPI.openAI.model, "instructions": instructions,
                                          "audio": ["format": ["type": "audio/pcm", "rate": 24000], "output": ["voice": voice]]]]
}
/// Chief's lines, to be read exactly under the hand-off they answer (the prompting guide's read-aloud wording, plus: "(exit 2)" was
/// read as "open parenthesis exit two close parenthesis" without the last sentence).
func liveRead(_ delegation: String, _ text: String) -> [String: Any] {
    ["type": "session.instructions.append", "delegation_id": delegation, "content": sayExactly(text)]
}
/// The read-aloud wording around Chief's lines. No say tag of their own, even one a strip would make (</s</say>ay>), so the block ends only where it should.
func sayExactly(_ text: String) -> String {
    var t = text
    while let r = t.range(of: #"<\s*/?\s*say\b[^>]*>"#, options: [.regularExpression, .caseInsensitive]) { t.replaceSubrange(r, with: "") }
    return "Say the following aloud exactly as written, word for word, without an introduction or explanation. "
        + "Punctuation and symbols are for phrasing; never read them out: <say>\(t)</say>"
}
/// Two appends before it starts on either can lose one (measured), so the next waits until it is saying this one:
/// the first two plain words of what was sent (numbers are spoken as words, so they don't count), heard in its transcript.
func liveCue(_ text: String) -> String? {
    let w = text.lowercased().components(separatedBy: CharacterSet.letters.inverted).filter { !$0.isEmpty }
    return w.isEmpty ? nil : w.prefix(2).joined(separator: " ")
}
func cueHeard(_ cue: String, _ said: String) -> Bool {
    said.lowercased().components(separatedBy: CharacterSet.letters.inverted).filter { !$0.isEmpty }.joined(separator: " ").contains(cue)
}
/// Its transcript, as a caption: without the sound notes it adds ("[mouth noise]").
func liveCaption(_ s: String) -> String { s.replacingOccurrences(of: #"\s*\[[^\]]*\]"#, with: "", options: .regularExpression) }
/// 16-bit PCM loud enough to be speech, not the silence GPT-Live streams between turns.
func audible(_ pcm: Data) -> Bool {
    let n = pcm.count / 2
    guard n > 0 else { return false }
    let sum = pcm.withUnsafeBytes { p in (0..<n).reduce(0.0) { let v = Double(Int16(littleEndian: p.loadUnaligned(fromByteOffset: $1 * 2, as: Int16.self))); return $0 + v * v } }
    return (sum / Double(n)).squareRoot() > 150
}

// The socket is our own RFC 6455 client on an NWConnection, not URLSessionWebSocketTask. Measured 2026-11-20: api.openai.com
// upgrades over HTTP/1.1 only. Carried over HTTP/2 as an extended CONNECT (RFC 8441), the same request gets Cloudflare's
// "400 Bad Request" page (its SETTINGS lack ENABLE_CONNECT_PROTOCOL). URLSession picks the protocol itself and hides a refused
// upgrade's body. Here TLS offers only http/1.1, and a refusal's status, message and request id are read off the reply.

let liveALPN = ["http/1.1"]
/// The upgrade request: plain HTTP/1.1, the key in `header` (GPT-Live's: a bearer token).
func wsHandshake(host: String, path: String, key: String, nonce: String, header: String = "Authorization: Bearer ") -> Data {
    let clean = { (s: String) in s.replacingOccurrences(of: #"[\r\n\0]"#, with: "", options: .regularExpression) }
    return Data(("GET \(clean(path)) HTTP/1.1\r\nHost: \(clean(host))\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: \(clean(nonce))\r\n"
        + "Sec-WebSocket-Version: 13\r\n\(clean(header))\(clean(key))\r\nUser-Agent: Greenlight\r\n\r\n").utf8)
}
/// What a server must answer to `nonce` in Sec-WebSocket-Accept.
func wsAccept(_ nonce: String) -> String { Data(Insecure.SHA1.hash(data: Data((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").utf8))).base64EncodedString() }
/// A reply's head once it has all come in (nil before): status, headers by lowercase name, and the bytes after it.
func wsReply(_ d: Data) -> (status: Int, headers: [String: String], rest: Data)? {
    guard let r = d.range(of: Data("\r\n\r\n".utf8)) else { return nil }
    let head = String(decoding: d[..<r.lowerBound], as: UTF8.self)  // never nil: a stray byte can't hide the status
    var lines = head.components(separatedBy: "\r\n"), h = [String: String]()
    let st = lines.removeFirst().split(separator: " ")
    for l in lines { if let c = l.firstIndex(of: ":") { h[l[..<c].lowercased()] = l[l.index(after: c)...].trimmingCharacters(in: .whitespaces) } }
    return (st.count > 1 ? Int(st[1]) ?? 0 : 0, h, Data(d[r.upperBound...]))
}
/// Whether a refusal's body has all come in: by its length, the last chunk, or (neither) when the server closes.
func wsBodyDone(_ h: [String: String], _ body: Data) -> Bool {
    if let n = h["content-length"].flatMap(Int.init) { return body.count >= n }
    return h["transfer-encoding"]?.lowercased() == "chunked" && unchunk(body).done
}
/// A chunked body's data, and whether its last (zero) chunk has come.
func unchunk(_ body: Data) -> (data: Data, done: Bool) {
    var out = Data(), at = body.startIndex
    while let eol = body[at...].range(of: Data("\r\n".utf8)),
          let n = Int(String(decoding: body[at..<eol.lowerBound], as: UTF8.self).split(separator: ";").first.map { $0.trimmingCharacters(in: .whitespaces) } ?? "", radix: 16) {
        if n == 0 { return (out, true) }
        guard n > 0, n <= 64 << 10, body.distance(from: eol.upperBound, to: body.endIndex) - 2 >= n else { break }
        let end = body.index(eol.upperBound, offsetBy: n)
        out += body[eol.upperBound..<end]
        at = body.index(end, offsetBy: 2)
    }
    return (out, false)
}
/// A reply's body as sent: a chunked one without its chunk sizes (an error's JSON can span chunks).
func httpBody(_ h: [String: String], _ body: Data) -> Data { h["transfer-encoding"]?.lowercased() == "chunked" ? unchunk(body).data : body }
/// A refused upgrade's reason: OpenAI's error message (from the body, else its base64 `x-error-json` header), an HTML page's
/// title ("400 Bad Request" from Cloudflare), or the body's text. Never empty: a reply with none of these is named by its server
/// and type, so whatever answered can still be told apart (OpenAI, Cloudflare, or something in between).
func liveRefusal(_ body: Data, _ h: [String: String] = [:]) -> String {
    func message(_ t: String) -> String? {
        guard let a = t.firstIndex(of: "{"), let b = t.lastIndex(of: "}"), a < b,
              let j = try? JSONSerialization.jsonObject(with: Data(t[a...b].utf8)) as? [String: Any] else { return nil }
        let e = j["error"] as? [String: Any], m = (e?["message"] as? String ?? j["message"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let m, !m.isEmpty { return m }
        let code = [e?["code"], e?["type"]].compactMap { ($0 as? String)?.trimmingCharacters(in: .whitespaces).nilIfEmpty }.first
        return code.map { "error \($0)" }  // OpenAI's code when its message is blank
    }
    let t = String(decoding: body, as: UTF8.self)
    if let m = message(t) { return m }
    if let x = h["x-error-json"].flatMap({ Data(base64Encoded: $0) }), let m = message(String(decoding: x, as: UTF8.self)) { return m }
    let title = t.range(of: #"(?i)(?<=<title)(\s[^>]*)?>[^<]*"#, options: .regularExpression).map { t[$0].drop { $0 != ">" }.dropFirst().trimmingCharacters(in: .whitespacesAndNewlines) }
    if let title, !title.isEmpty { return title }
    let plain = title != nil ? "" : t.trimmingCharacters(in: .whitespacesAndNewlines)  // a page with a blank title: no markup
    if !plain.isEmpty { return String(plain.prefix(120)) }
    let from = [h["server"], h["content-type"]].compactMap { $0 }.joined(separator: ", ")
    return "an empty reply" + (from.isEmpty ? "" : " from \(from)")
}
/// What identifies a reply in a support request or a server log: OpenAI's request id, else Cloudflare's ray.
func liveReplyRef(_ h: [String: String]) -> String? {
    if let r = h["x-request-id"], !r.isEmpty { return "request \(r)" }
    if let r = h["cf-ray"], !r.isEmpty, r != "-" { return "cf-ray \(r)" }
    return nil
}
enum WSMessage: Equatable { case text(Data), binary(Data), ping(Data), pong, close(Int, String) }
/// One frame. A client masks its frames (RFC 6455 5.3); pass no mask for a server's.
func wsFrame(_ op: UInt8, _ payload: Data, mask: [UInt8]? = (0..<4).map { _ in UInt8.random(in: 0...255) }, fin: Bool = true) -> Data {
    var f = Data([(fin ? 0x80 : 0) | op]), n = payload.count, m: UInt8 = mask == nil ? 0 : 0x80
    if n < 126 { f.append(m | UInt8(n)) }
    else if n <= 0xFFFF { f.append(m | 126); f.append(contentsOf: [UInt8(n >> 8), UInt8(n & 0xFF)]) }
    else { f.append(m | 127); f.append(contentsOf: (0..<8).reversed().map { UInt8((n >> ($0 * 8)) & 0xFF) }) }
    guard let k = mask else { return f + payload }
    f.append(contentsOf: k)
    n = 0
    f.append(contentsOf: payload.map { b in defer { n += 1 }; return b ^ k[n & 3] })
    return f
}
/// Frames, however the bytes arrive: whole messages out (fragments joined), with pings and closes.
struct WSReader {
    private var buf = [UInt8](), frag = Data(), fragOp: UInt8 = 0
    static let limit = 16 << 20
    var broken = false  // a frame over the limit: the socket is closed
    mutating func feed(_ d: Data) -> [WSMessage] {
        buf += d
        var out = [WSMessage]()
        while !broken, buf.count >= 2 {
            let fin = buf[0] & 0x80 != 0, op = buf[0] & 0x0F, masked = buf[1] & 0x80 != 0
            var n = Int(buf[1] & 0x7F), at = 2
            if n == 126 { guard buf.count >= 4 else { break }; n = Int(buf[2]) << 8 | Int(buf[3]); at = 4 }
            else if n == 127 { guard buf.count >= 10 else { break }; n = buf[2..<10].reduce(0) { $0 << 8 | Int($1) }; at = 10 }
            if n > WSReader.limit || n < 0 { broken = true; break }
            let k = masked ? at : -1
            if masked { at += 4 }
            guard buf.count >= at + n else { break }
            var p = Data(buf[at..<at + n])
            if k >= 0 { let key = Array(buf[k..<k + 4]); p = Data(p.enumerated().map { $1 ^ key[$0 & 3] }) }
            buf.removeFirst(at + n)
            switch op {
            case 0x8: let c = p.count >= 2 ? Int(p[p.startIndex]) << 8 | Int(p[p.startIndex + 1]) : 1005
                out.append(.close(c, String(decoding: p.dropFirst(2), as: UTF8.self)))
            case 0x9: out.append(.ping(p))
            case 0xA: out.append(.pong)
            case 0x0, 0x1, 0x2:
                if op != 0 { frag = Data(); fragOp = op }
                frag += p
                if frag.count > WSReader.limit { broken = true; break }
                if fin { out.append(fragOp == 0x2 ? .binary(frag) : .text(frag)); frag = Data() }
            default: break
            }
        }
        return out
    }
}

private let liveLog = Logger(subsystem: "dev.greenlight.app", category: "live")

/// One GPT-Live or Gemini Live session over a WebSocket. Events come to `on` on the main queue; `send` and `mic` are safe from any thread.
final class LiveVoice {
    /// Which voice it talks to: set before open() (and before the engine's mic tap reads `fmt`).
    var api = LiveAPI.openAI { didSet { fmt = LiveVoice.pcm(api.micRate) } }
    private(set) var fmt = LiveVoice.pcm(24000)  // what the mic goes as; both voices speak 24 kHz (Speech.fmt)
    static func pcm(_ rate: Double) -> AVAudioFormat { AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true)! }
    let q = DispatchQueue(label: "live")
    /// One socket's state, touched only on q. Callbacks from a socket that isn't `sock` any more are ignored.
    private final class Sock {
        let c: NWConnection, nonce: String, key: String, gen: Int, api: LiveAPI
        var waited: NWError?, up = false, started = false, dead = false, head = Data(), reply: (status: Int, headers: [String: String])?, body = Data(), reader = WSReader(), queued = [Data]()
        var open: Bool { up && (started || !api.waitsForStart) }  // past the hello: anything may go
        init(_ c: NWConnection, _ key: String, _ gen: Int, _ api: LiveAPI) { self.c = c; self.key = key; self.gen = gen; self.api = api; nonce = Data((0..<16).map { _ in UInt8.random(in: 0...255) }).base64EncodedString() }
    }
    private let genLock = NSLock()
    private var liveGen = 0
    private func isCurrent(_ g: Int) -> Bool { genLock.lock(); defer { genLock.unlock() }; return liveGen == g }
    private var sock: Sock?
    var pending = Data(), on: ((LiveEvent) -> Void)?
    /// Where the socket goes: the API's host over TLS; the selftest's fake server is plain TCP on this Mac.
    var endpoint: (host: String, port: UInt16, tls: Bool)?
    /// The last open's, to resume it (Gemini Live: Google documents connections of about 10 minutes) with the newest handle.
    private var last: (key: String, voice: String, preview: Bool)?, handle: String?
    var resumable: Bool { q.sync { handle != nil } && last != nil }

    func open(_ key: String, voice: String? = nil, preview: Bool = false, _ on: @escaping (LiveEvent) -> Void) {
        q.sync { handle = nil }
        start(key, voice ?? api.voice, preview, nil, on)
    }
    /// The same session on a new connection, from where the last handle left it (its .started doesn't restart voice mode).
    func resume() {
        guard let l = last, let on, let h = q.sync(execute: { handle }) else { return }
        start(l.key, l.voice, l.preview, h, on)
    }
    private func start(_ key: String, _ voice: String, _ preview: Bool, _ h: String?, _ on: @escaping (LiveEvent) -> Void) {
        close()
        last = (key, voice, preview)
        let tls = NWProtocolTLS.Options()
        for p in liveALPN { sec_protocol_options_add_tls_application_protocol(tls.securityProtocolOptions, p) }
        let e = endpoint ?? (api.host, 443, true)
        genLock.lock(); liveGen += 1; let g = liveGen; genLock.unlock()
        let s = Sock(NWConnection(host: .init(e.host), port: .init(rawValue: e.port)!, using: e.tls ? NWParameters(tls: tls) : .tcp), key, g, api)
        q.async { self.sock = s; self.pending = Data() }
        self.on = on
        s.c.stateUpdateHandler = { [weak self, weak s] st in if let s { self?.state(s, st) } }  // weak: the connection keeps its handler
        s.c.start(queue: q)
        send(api.hello(voice, preview, h))  // goes out once the upgrade is through
        q.asyncAfter(deadline: .now() + 10) { [weak self] in if let self, !s.open { self.end(s, s.waited.map { LiveVoice.why(0, "", $0, api: s.api) } ?? "didn't answer in time") } }
    }
    private func state(_ s: Sock, _ st: NWConnection.State) {
        switch st {
        case .ready:
            s.waited = nil  // it got through: a later timeout is the server's
            s.c.send(content: wsHandshake(host: s.api.host, path: s.api.path, key: s.key, nonce: s.nonce, header: s.api.keyHeader), completion: .contentProcessed { _ in })
            read(s)
        case .waiting(let e): s.waited = e  // Network retries from here (a path that's down, a refused connection); the deadline says why
        case .failed(let e): end(s, LiveVoice.why(0, "", e, api: s.api))
        default: break
        }
    }
    private func read(_ s: Sock) {
        s.c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [weak self] d, _, done, err in
            guard let self, !s.dead else { return }
            if let d, !d.isEmpty { s.up ? self.frames(s, d) : self.upgrade(s, d) }
            if s.dead { return }
            if done || err != nil {
                if !s.up, let r = s.reply { return self.refused(s, r.status, r.headers) }
                return self.end(s, err.map { LiveVoice.why(0, "", $0, api: s.api) } ?? (s.up ? "lost the connection" : "closed the connection before answering"))
            }
            self.read(s)
        }
    }
    /// The reply to the upgrade: 101 and the right accept opens the socket; anything else is a refusal, read to its end.
    private func upgrade(_ s: Sock, _ d: Data) {
        if s.reply != nil {
            if s.body.count < 64 << 10 { s.body += d.prefix((64 << 10) - s.body.count) }
            if s.body.count >= 64 << 10 || wsBodyDone(s.reply!.headers, s.body) { refused(s, s.reply!.status, s.reply!.headers) }
            return
        }
        s.head += d
        guard let r = wsReply(s.head) else { if s.head.count > 64 << 10 { end(s, "sent a reply Greenlight can't read") }; return }
        s.head = Data()
        guard r.status == 101 else {
            s.reply = (r.status, r.headers); s.body = r.rest
            if wsBodyDone(r.headers, s.body) { refused(s, r.status, r.headers) }
            else { q.asyncAfter(deadline: .now() + 2) { [weak self] in self?.refused(s, r.status, r.headers) } }
            return
        }
        guard r.headers["sec-websocket-accept"] == wsAccept(s.nonce) else { return end(s, "answered the upgrade wrongly (a proxy in the way?)") }
        s.up = true
        flush(s)
        if !r.rest.isEmpty { frames(s, r.rest) }
    }
    private func refused(_ s: Sock, _ status: Int, _ h: [String: String]) {
        guard !s.dead else { return }
        let m = liveRefusal(httpBody(h, s.body), h), ref = liveReplyRef(h)
        // the headers that tell one server from another, for Console (not x-error-json or cookies: they can carry account details)
        let shown = ["server", "content-type", "content-length", "transfer-encoding", "connection", "via", "cf-ray", "x-request-id"]
        let hdrs = shown.compactMap { k in h[k].map { "\(k): \($0)" } }.joined(separator: "; ")
        let refText = ref ?? "no request id"
        liveLog.error("\(s.api.name, privacy: .public): upgrade refused, HTTP \(status, privacy: .public), \(refText, privacy: .public): \(m, privacy: .public) [\(hdrs, privacy: .public)]")
        end(s, LiveVoice.why(status, m, ref: ref, api: s.api))
    }
    private func frames(_ s: Sock, _ d: Data) {
        for m in s.reader.feed(d) {
            switch m {
            case .text(let p), .binary(let p):
                let es = s.api.events(p)
                for e in es {
                    if case .resumable(let h) = e { handle = h }
                    if e == .started, !s.started { s.started = true; flush(s) }
                }
                if !es.isEmpty { DispatchQueue.main.async { if self.isCurrent(s.gen) { es.forEach { self.on?($0) } } } }
            case .ping(let p): s.c.send(content: wsFrame(0xA, p), completion: .contentProcessed { _ in })
            case .pong: break
            case .close(let c, let why):
                if c != 1000 { liveLog.notice("\(s.api.name, privacy: .public) closed: \(c, privacy: .public) \(why, privacy: .public)") }
                return end(s, s.api.closed(c, why) ?? (c == 1000 || c == 1005 ? "closed the connection" : "closed the connection (\(c)\(why.isEmpty ? "" : ": \(why)"))"),
                           last: wsFrame(0x8, Data([0x03, 0xE8])))  // the close's answer, sent before the socket goes
            }
        }
        if s.reader.broken { end(s, "sent a message over 16 MB") }
    }
    /// On q: the socket is done; voice mode hears why, unless it has moved on to another.
    private func end(_ s: Sock, _ why: String, last: Data? = nil) {
        guard !s.dead else { return }
        s.dead = true
        if sock === s { sock = nil }
        if let last { s.c.send(content: last, completion: .contentProcessed { _ in s.c.cancel() }) } else { s.c.cancel() }
        DispatchQueue.main.async { if self.isCurrent(s.gen) { self.on?(.closed(why)) } }
    }
    /// On q: a text frame, now or once the upgrade (and, for Gemini Live, its setupComplete) is through.
    private func write(_ s: Sock, _ text: String) {
        let f = wsFrame(0x1, Data(text.utf8))
        if s.open { s.c.send(content: f, completion: .contentProcessed { _ in }) } else { s.queued.append(f) }
    }
    /// On q: what waited goes, the hello first; Gemini Live gets the rest once it has answered the hello.
    private func flush(_ s: Sock) {
        let n = s.open ? s.queued.count : min(1, s.queued.count)
        s.queued.prefix(n).forEach { s.c.send(content: $0, completion: .contentProcessed { _ in }) }
        s.queued.removeFirst(n)
    }
    func send(_ o: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: o), let s = String(data: d, encoding: .utf8) else { return }
        q.async { if let k = self.sock, !k.dead { self.write(k, s) } }
    }
    /// Mic audio, already in `fmt` (16-bit mono), sent in 100 ms pieces once the WebSocket upgrade (and Gemini Live's setup) is through.
    /// Dropped before upgrade so a slow TCP/TLS connect never flushes a >5 s burst that trips input_audio_rate_limit_exceeded.
    /// `silent`: voice mode is muted, so zeros of the same length go instead (as they do for any buffer reaching `q` after the mute).
    func mic(_ b: AVAudioPCMBuffer, silent: Bool = false) {
        guard let p = b.int16ChannelData, b.frameLength > 0 else { return }
        let n = Int(b.frameLength) * 2, d = silent ? Data(count: n) : Data(bytes: p[0], count: n)
        q.async {
            guard let k = self.sock, !k.dead, k.open else { self.pending = Data(); return }
            self.pending += self.muted ? Data(count: n) : d
            guard self.pending.count >= Int(k.api.micRate) / 5 else { return }  // 100 ms of 16-bit samples
            let o = k.api.audio(self.pending.base64EncodedString())
            self.pending = Data()
            if let j = try? JSONSerialization.data(withJSONObject: o), let s = String(data: j, encoding: .utf8) { self.write(k, s) }
        }
    }
    /// Voice mode's mute, on `q` like the audio itself: a buffer the tap let through just before the mute, queued after this, goes as
    /// silence, and whatever wasn't sent yet is dropped.
    private var muted = false
    func mute(_ m: Bool) { q.async { self.muted = m; if m { self.pending = Data() } } }
    func close() {
        genLock.lock(); liveGen += 1; genLock.unlock()
        on = nil
        q.async {
            guard let s = self.sock else { return }
            self.sock = nil
            guard !s.dead else { return }
            s.dead = true
            guard s.up else { return s.c.cancel() }
            if let b = s.api.bye { s.c.send(content: wsFrame(0x1, Data(b.utf8)), completion: .contentProcessed { _ in }) }
            s.c.send(content: wsFrame(0x8, Data([0x03, 0xE8])), completion: .contentProcessed { _ in s.c.cancel() })
            self.q.asyncAfter(deadline: .now() + 2) { s.c.cancel() }
        }
    }
    /// Why the socket failed, in words: an HTTP status with the server's reason, or a network error.
    /// `ref` (a request id) goes on every refusal, so a screenshot of one is enough to look it up.
    static func why(_ code: Int, _ detail: String = "", _ err: Error? = nil, ref: String? = nil, api: LiveAPI = .openAI) -> String {
        let d = detail.hasPrefix("\(code) ") ? String(detail.dropFirst("\(code) ".count)) : detail  // Cloudflare's title has the code
        let r = d.hasSuffix(".") ? String(d.dropLast()) : d
        let more = (r.isEmpty ? "" : ": \(r)") + (ref.map { "; \($0)" } ?? "")
        switch code {
        case 401: return "refused the \(api.keyName) key (401\(ref.map { "; \($0)" } ?? ""))"
        case 403, 404: return "isn't available to this \(api.keyName) key's project (\(code)\(more)): it needs access to \(api.model)"
        case 429: return "is over its rate or concurrent-session limit (429\(more))"
        case 0: break
        default: return "refused the connection (\(code)\(more))"
        }
        if let e = err as? NWError {
            if case .posix(let c) = e, c == .ETIMEDOUT { return "didn't answer in time" }
            if case .dns = e { return "couldn't look up \(api.host) (\(e.localizedDescription)); is this Mac online?" }
            if case .tls = e { return "couldn't make a secure connection to \(api.host) (\(e.localizedDescription)); a proxy or security tool may be intercepting it" }
            return "couldn't reach \(api.host) (\(e.localizedDescription)); a firewall like Little Snitch may be blocking it"
        }
        return err.map { "lost the connection (\($0.localizedDescription))" } ?? "lost the connection"
    }
}

// MARK: Settings' GPT-Live and Gemini Live voice preview
//
// GPT-Live has no text-to-speech endpoint, and OpenAI's TTS has only two of its voices (marin, cedar), so a preview is a short session
// of its own. Told to speak first, it says one line with no hand-off. It speaks only while it hears something, so it hears silence.
// Measured 2026-11-20: 3 of 3 sessions said the line exactly, with the first audio ~1.9 s after opening.

let livePreviewLine = "Hello. This is how I sound."
let livePreviewRule = "You are a voice preview. As soon as the session starts, before the user says anything, say exactly: \(livePreviewLine) Then stay silent."

/// Which of a preview's audio to play, and when it's over: nothing before the first speech (GPT-Live streams silence), then all of it
/// until 0.8 s of quiet, or 8 s of it in all (it shouldn't ramble, but a preview stays short).
struct PreviewTrack {
    var spoke = false, quiet = 0.0, length = 0.0
    mutating func take(_ pcm: Data) -> (play: Bool, done: Bool) {
        let loud = audible(pcm), secs = Double(pcm.count) / 48000
        if !spoke { guard loud else { return (false, false) }; spoke = true }
        quiet = loud ? 0 : quiet + secs
        length += secs
        return (true, quiet > 0.8 || length >= 8)
    }
}

/// Whether the output the voice plays on (the picked one, else the default) is muted (then a preview isn't worth a session).
func outputMuted() -> Bool {
    guard let dev = AudioPick.output.connected ?? systemAudioDevice(.output) else { return false }
    var m = UInt32(0), size = UInt32(MemoryLayout<UInt32>.size)
    var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyMute, mScope: kAudioDevicePropertyScopeOutput, mElement: kAudioObjectPropertyElementMain)
    return AudioObjectGetPropertyData(dev, &a, 0, nil, &size, &m) == noErr && m != 0
}

// MARK: Audio devices (Settings › Chat & voice › Microphone & speakers)

/// A Core Audio device the voice can use: its UID (stable across unplugging; what's saved) and its name.
struct AudioDevice: Hashable { let uid: String, name: String }

/// The mic and the speakers picked in Settings: `ud` holds the device's UID ("" or unset: the system default) and the name it had,
/// so a pick that's unplugged still reads as itself. Never the Mac's own default: that's left alone.
enum AudioPick: String {
    case input = "audioIn", output = "audioOut"
    var scope: AudioObjectPropertyScope { self == .input ? kAudioDevicePropertyScopeInput : kAudioDevicePropertyScopeOutput }
    var uid: String { ud.string(forKey: rawValue) ?? "" }
    var name: String { ud.string(forKey: rawValue + "Name") ?? "" }
    func set(_ d: AudioDevice?) { ud.set(d?.uid ?? "", forKey: rawValue); ud.set(d?.name ?? "", forKey: rawValue + "Name") }
    /// The picked device's ID while it's connected; nil with no pick or when it's gone.
    var connected: AudioObjectID? { uid.isEmpty ? nil : coreAudioDevices(scope).first { $0.1.uid == uid }?.0 }
}

/// What a pick comes to with these devices connected: the system default (no pick), the pick, or the default standing in for a
/// pick that isn't connected.
enum AudioRoute: String { case system, picked, missing }
func audioRoute(_ uid: String, _ present: [AudioDevice]) -> AudioRoute { uid.isEmpty ? .system : present.contains { $0.uid == uid } ? .picked : .missing }

/// The devices with channels in this scope, as Settings lists them. --unittest and --uitest get `AudioDevices.fake` instead: no
/// real names in a screenshot, and a CI Mac with no audio hardware still has a list.
func coreAudioDevices(_ scope: AudioObjectPropertyScope) -> [(AudioObjectID, AudioDevice)] {
    if let fake = AudioDevices.fake { return (scope == kAudioDevicePropertyScopeInput ? fake.0 : fake.1).enumerated().map { (AudioObjectID(9000 + $0.offset), $0.element) } }
    let sys = AudioObjectID(kAudioObjectSystemObject)
    var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(0)
    guard AudioObjectGetPropertyDataSize(sys, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(sys, &a, 0, nil, &size, &ids) == noErr else { return [] }
    return ids.compactMap { id in
        // Voice processing's own aggregate (VPAUAggregateAudioDevice), the system's and ours (duplexDevice), and other hidden devices
        // aren't anything to pick
        guard audioChannels(id, scope) > 0, audioUInt(id, kAudioDevicePropertyIsHidden) == 0,
              let uid = audioString(id, kAudioDevicePropertyDeviceUID), !uid.isEmpty, !uid.hasPrefix("VPAUAggregate"), !uid.hasPrefix("CADefaultDeviceAggregate"), !uid.hasPrefix("dev.greenlight.voice."),
              let name = audioString(id, kAudioObjectPropertyName) else { return nil }
        return (id, AudioDevice(uid: uid, name: name))
    }
}

/// The Mac's default input or output device.
func systemAudioDevice(_ p: AudioPick) -> AudioObjectID? {
    let id = audioUInt(AudioObjectID(kAudioObjectSystemObject), p == .input ? kAudioHardwarePropertyDefaultInputDevice : kAudioHardwarePropertyDefaultOutputDevice)
    return id.flatMap { $0 == 0 ? nil : $0 }
}

/// Points an I/O unit's `element` at the picked device: element 0 of an input-only or output-only engine's unit, or one side of the
/// voice-processing unit (1 the mic, 0 the output). With no pick, a unit still on the default is left alone, so it keeps following the
/// system default as before, and one pinned earlier (a pick since cleared) goes back to the default. A pick that isn't connected, or
/// one the unit refuses (gone between the listing and the set), gets the system default. Returns the route it took (the tests read it).
@discardableResult func pinAudio(_ unit: AudioUnit?, _ p: AudioPick, element: AudioUnitElement = 0) -> AudioRoute {
    guard let unit else { return p.uid.isEmpty ? .system : .missing }
    let size = UInt32(MemoryLayout<AudioDeviceID>.size), picked = p.connected
    func set(_ id: AudioObjectID) -> Bool { var id = id; return AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, element, &id, size) == noErr }
    if p.uid.isEmpty {
        var cur = AudioDeviceID(0), n = size
        if let def = systemAudioDevice(p), AudioUnitGetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, element, &cur, &n) == noErr, cur != def { _ = set(def) }
        return .system
    }
    if let picked, set(picked) { return .picked }
    if picked != nil { liveLog.error("voice: couldn't set the \(p.rawValue, privacy: .public) device") }
    if let def = systemAudioDevice(p) { _ = set(def) }
    return .missing
}

/// A private device (this process only) of a mic and an output, for voice mode without voice processing: macOS runs an engine's
/// input and output on one unit, so one device has to carry both (as the system's own default aggregate does). The output's clock
/// leads and the mic's drift is corrected. Destroy it with AudioHardwareDestroyAggregateDevice once the engine is off it.
func duplexDevice(_ mic: AudioObjectID, _ out: AudioObjectID) -> AudioObjectID? {
    guard let m = audioString(mic, kAudioDevicePropertyDeviceUID), let o = audioString(out, kAudioDevicePropertyDeviceUID) else { return nil }
    let d: [String: Any] = [kAudioAggregateDeviceUIDKey: "dev.greenlight.voice.\(UUID().uuidString)", kAudioAggregateDeviceNameKey: "Greenlight voice",
                            kAudioAggregateDeviceIsPrivateKey: 1, kAudioAggregateDeviceMainSubDeviceKey: o,
                            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: o], [kAudioSubDeviceUIDKey: m, kAudioSubDeviceDriftCompensationKey: 1]]]
    var id = AudioObjectID(0)
    return AudioHardwareCreateAggregateDevice(d as CFDictionary, &id) == noErr && id != 0 ? id : nil
}

extension AVAudioIONode {
    /// The node's I/O unit. macOS 27 lends it through withAudioUnit and deprecated `audioUnit` (see `link`'s note).
    func withUnit<R>(_ body: (AudioUnit?) -> R) -> R {
        #if compiler(>=6.4)
        if #available(macOS 27, *) { return withAudioUnit { u in body(u) } } else { return body(audioUnit) }
        #else
        return body(audioUnit)
        #endif
    }
    /// pinAudio on this node's unit.
    @discardableResult func pin(_ p: AudioPick, element: AudioUnitElement = 0) -> AudioRoute { withUnit { pinAudio($0, p, element: element) } }
}

private func audioUInt(_ id: AudioObjectID, _ sel: AudioObjectPropertySelector) -> UInt32? {
    var a = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var v = UInt32(0), size = UInt32(MemoryLayout<UInt32>.size)
    return AudioObjectGetPropertyData(id, &a, 0, nil, &size, &v) == noErr ? v : nil
}
private func audioString(_ id: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var a = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    var s: Unmanaged<CFString>?
    let err = withUnsafeMutablePointer(to: &s) { AudioObjectGetPropertyData(id, &a, 0, nil, &size, $0) }
    return err == noErr ? s?.takeRetainedValue() as String? : nil
}
func audioChannels(_ id: AudioObjectID, _ scope: AudioObjectPropertyScope) -> Int {
    var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreamConfiguration, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(0)
    guard AudioObjectGetPropertyDataSize(id, &a, 0, nil, &size) == noErr, size > 0 else { return 0 }
    let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
    defer { raw.deallocate() }
    guard AudioObjectGetPropertyData(id, &a, 0, nil, &size, raw) == noErr else { return 0 }
    return UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self)).reduce(0) { $0 + Int($1.mNumberChannels) }
}

/// The connected mics and outputs for Settings' pickers, kept current as devices come and go.
final class AudioDevices: ObservableObject {
    static let shared = AudioDevices()
    /// (inputs, outputs) under --unittest and --uitest, in place of the real ones.
    static var fake: ([AudioDevice], [AudioDevice])? = unittest || uitest
        ? ([AudioDevice(uid: "test-mic", name: "Built-in Microphone"), AudioDevice(uid: "test-usb", name: "USB Headset")],
           [AudioDevice(uid: "test-spk", name: "Built-in Speakers"), AudioDevice(uid: "test-usb", name: "USB Headset")]) : nil
    @Published private(set) var inputs = [AudioDevice]()
    @Published private(set) var outputs = [AudioDevice]()
    /// Posted (on the main queue) when the Mac's default input or output changes; userInfo["input"] says which.
    static let defaultsChanged = Notification.Name("greenlightAudioDefaultsChanged")
    /// Posted (on the main queue, after the lists are current) when a device comes or goes.
    static let listChanged = Notification.Name("greenlightAudioDevicesChanged")
    private init() {
        refresh()
        let sys = AudioObjectID(kAudioObjectSystemObject)
        var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        AudioObjectAddPropertyListenerBlock(sys, &a, .main) { [weak self] _, _ in
            self?.refresh(); NotificationCenter.default.post(name: AudioDevices.listChanged, object: nil)
        }
        for sel in [kAudioHardwarePropertyDefaultInputDevice, kAudioHardwarePropertyDefaultOutputDevice] {
            var d = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
            let input = sel == kAudioHardwarePropertyDefaultInputDevice
            AudioObjectAddPropertyListenerBlock(sys, &d, .main) { _, _ in NotificationCenter.default.post(name: AudioDevices.defaultsChanged, object: nil, userInfo: ["input": input]) }
        }
    }
    func refresh() { inputs = coreAudioDevices(kAudioDevicePropertyScopeInput).map(\.1); outputs = coreAudioDevices(kAudioDevicePropertyScopeOutput).map(\.1) }
    func list(_ p: AudioPick) -> [AudioDevice] { p == .input ? inputs : outputs }
}

/// Dictation's recording: Settings' mic (else the default) into voiceFile as 16 kHz mono 16-bit WAV, each buffer's level to `meter`.
/// An engine, not AVAudioRecorder: that one can't be pointed at a device. The engine stops itself when the devices change (the mic
/// unplugged, AirPods switching format as their mic opens): it starts again on the new format, the picked mic else the default, into
/// the same file. Only if it can't (or keeps changing) does `lost` say so, and what it heard until then is kept.
final class Dictation: @unchecked Sendable {  // `file` is under `lock`; the rest is touched on the main thread only
    let engine = AVAudioEngine()
    private let lock = NSLock()
    private var file: AVAudioFile?  // the tap writes only while it's here; stop() takes it away first
    private var obs: NSObjectProtocol?
    private let meter: (Float) -> Void
    private var restarts = 0, lastChange = Date.distantPast  // a device that changes again on every start gets three, then `lost`

    init?(meter: @escaping (Float) -> Void, lost: @escaping () -> Void) {
        self.meter = meter
        let wav: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
                                  AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false]
        guard let f = try? AVAudioFile(forWriting: voiceFile, settings: wav, commonFormat: .pcmFormatFloat32, interleaved: false) else { return nil }
        file = f
        guard run() else { return nil }
        // Apple: don't stop or free the engine inside its own configuration-change notification. Recover (or give up, which frees
        // it) on the next turn of the main queue.
        obs = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in DispatchQueue.main.async {
            guard let self, self.obs != nil else { return }  // stopped meanwhile
            self.engine.stop(); self.engine.inputNode.removeTap(onBus: 0)
            self.restarts = Date().timeIntervalSince(self.lastChange) < 5 ? self.restarts + 1 : 1  // only changes close together count
            self.lastChange = Date()
            if self.restarts > 3 || !self.run() { lost() }
        } }
    }

    /// Taps the mic in its current format and starts the engine; false when there's no mic or it won't start.
    private func run() -> Bool {
        let input = engine.inputNode
        if !AudioPick.input.uid.isEmpty { input.pin(.input) }  // nothing picked: the engine follows the default as AVAudioRecorder did
        lock.lock(); let fmt = file?.processingFormat; lock.unlock()
        let inF = input.outputFormat(forBus: 0)
        guard let fmt, inF.sampleRate > 0, inF.channelCount > 0,  // no mic: a tap would raise, not throw
              let conv = AVAudioConverter(from: inF, to: fmt) else { return false }
        if inF.channelCount > 1 { conv.channelMap = [0] }
        let meter = meter
        do {
            try input.tap(onBus: 0, bufferSize: 1024, format: inF) { [weak self] b, _ in
                guard let self, let m = convert(b, conv, fmt) else { return }
                self.lock.lock(); try? self.file?.write(from: m); self.lock.unlock()
                let l = level(m)
                DispatchQueue.main.async { meter(l) }
            }
            engine.prepare(); try engine.start()
            return true
        } catch { input.removeTap(onBus: 0); return false }
    }

    /// Stops recording and finishes the WAV: close() writes its header (on macOS 14, dropping the last reference to it does).
    func stop() {
        if let obs { NotificationCenter.default.removeObserver(obs) }
        obs = nil
        engine.stop(); engine.inputNode.removeTap(onBus: 0)
        lock.lock(); let f = file; file = nil; lock.unlock()
        if #available(macOS 15, *) { f?.close() }
    }
}

/// Picking a GPT-Live or Gemini Live voice in Settings (or Test) says livePreviewLine in it (Gemini Live's once previewKick asks it to).
/// One preview at a time: a new pick, Stop, closing Settings, changing the speaking voice or starting voice mode ends the last one.
/// None while voice mode is on (that would talk over it) or while the Mac is muted. Its engine is output-only: the mic isn't touched.
final class LivePreview: ObservableObject {
    static let shared = LivePreview()
    enum Phase: Equatable { case idle, loading(String), playing(String), played(String), skipped(String), failed(String, String) }
    @Published private(set) var phase = Phase.idle
    private(set) var said = "", gen = 0, opened = 0
    /// Optional loopback endpoint override for offline `--unittest` preview tests.
    var testEndpoint: (host: String, port: UInt16, tls: Bool)?
    var testVolume: Float? { engine?.mainMixerNode.outputVolume }  // nil until an engine's up
    private var live: LiveVoice?, engine: AVAudioEngine?, node: AVAudioPlayerNode?, conv: AVAudioConverter?, feed: Timer?
    private(set) var scheduled = 0, played = 0
    private var track = PreviewTrack(), closed = false, api = LiveAPI.openAI
    private let out = AVAudioFormat(standardFormatWithSampleRate: 22050, channels: 1)!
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
        Speech.shared.tester?.stop()  // an earlier Test line in another voice
        if voiceOn { return phase = .skipped("\(LivePreview.voiceOnNote), so no preview (it would talk over it). \(voice.capitalized) takes over next time voice mode starts.") }
        if muted { return phase = .skipped("This Mac’s sound is muted: unmute it, then press ▶ to hear \(voice.capitalized).") }
        let g = gen
        phase = .loading(voice); self.api = api
        let key = key ?? api.key
        DispatchQueue.main.asyncAfter(deadline: .now() + settle) { [weak self] in
            guard let self, self.gen == g else { return }
            DispatchQueue.global(qos: .userInitiated).async { let k = key(); DispatchQueue.main.async { self.begin(voice, k, g) } }  // the key may wait on your shell: never on main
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
        if !AudioPick.output.uid.isEmpty { e.outputNode.pin(.output) }  // a new engine: with nothing picked it follows the default
        e.attach(n)
        if unittest { e.mainMixerNode.outputVolume = 0 }  // --unittest's loopback tone would beep the speakers on every run; the engine still runs, so playback callbacks are still tested
        do { try e.link(n, to: e.mainMixerNode, format: out); try e.start(); try n.start() } catch { return fail(voice, "the audio output didn’t start (\(error.localizedDescription))") }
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
            if let self, self.gen == g, !self.track.spoke { self.fail(voice, "\(api.name) didn’t speak within 12 s") }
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
                n.scheduleBuffer(o, completionCallbackType: .dataPlayedBack) { [weak self] _ in DispatchQueue.main.async {
                    guard let self, self.gen == g else { return }
                    self.played += 1
                    if self.closed && self.played >= self.scheduled { self.finish(voice) }
                } }
            }
        }
        if done { closeSession(voice) }
    }
    /// The line is over: no more audio from it, and the session goes; what's queued still plays out.
    private func closeSession(_ voice: String) {
        guard !closed else { return }
        closed = true
        feed?.invalidate(); feed = nil
        live?.close(); live = nil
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


/// The canvas in typed chat (#208): the stage's own page in a panel above the transcript, drawn when a typed reply has a
/// ```stage block or a table (which the transcript can't draw). Collapsing it is remembered.
final class Canvas: ObservableObject {
    @Published var has = false
    @Published var collapsed = ud.bool(forKey: "canvasCollapsed") {
        didSet {
            ud.set(collapsed, forKey: "canvasCollapsed")
            if !collapsed { fresh = false; DispatchQueue.main.async { [weak self] in self?.fit() } }  // your place in the transcript stays; refit once shown
        }
    }
    @Published var fresh = false  // drawn while collapsed: its header says so
    @Published var height: CGFloat = Canvas.preferredHeight ?? Canvas.tallest  // the panel's body: the height you dragged it to, else its content's, up to `tallest`
    static let tallest: CGFloat = 280, shortest: CGFloat = 96, tallestDragged: CGFloat = 720
    /// The height you dragged the panel to (#14), kept; nil: it fits its content.
    static var preferredHeight: CGFloat? { let h = ud.double(forKey: "canvasHeight"); return h > 0 ? canvasHeight(CGFloat(h)) : nil }
    /// Drags the panel to `h` (clamped); nil goes back to fitting its content.
    func prefer(_ h: CGFloat?) {
        ud.set(h.map { Double(canvasHeight($0)) } ?? 0, forKey: "canvasHeight")
        if let h { height = canvasHeight(h); core?.canvasTick += 1 } else { fit() }
    }
    /// The latest card drawn (#14): Copy Markdown copies it, Pop out shows it in its own window.
    private(set) var last: (f: String, arg: Any)?
    var markdown: String { last.map { stageMarkdown($0.f, $0.arg) } ?? "" }
    private var targets = StageTargets()
    private var pop: CanvasPopout?
    weak var core: Core?
    private var nav: Voice.StageNav?, pending = [(String, [Any])]()
    var queued: Int { pending.count }  // calls waiting for the page (tests)
    private(set) var webLoaded = false
    /// Returns `web` only if already instantiated, so passive probes never force-create a hidden WebView.
    var loadedWeb: WKWebView? { webLoaded ? web : nil }
    private(set) lazy var web: WKWebView = {
        webLoaded = true
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        UITestServer.installErrorCollector(cfg)
        let u = page("stage"), n = Voice.StageNav(u); nav = n
        n.ws = { [weak self] a, i in guard let self else { return }; self.core?.stageAct(a, self.targets.name(i)) }
        let v = WKWebView(frame: .zero, configuration: cfg)  // no message handlers: nothing on the canvas can reach the app
        v.navigationDelegate = n; v.uiDelegate = n
        v.setValue(false, forKey: "drawsBackground")
        n.loaded = { [weak self] in self?.flush() }
        if let u { v.loadFileURL(u, allowingReadAccessTo: u) }
        return v
    }()
    func draw(_ f: String, _ arg: Any) {
        has = true; last = (f, arg); pending.append((f, [arg])); if collapsed { fresh = true }
        if nav?.ready == true { flush() } else { _ = web }
        core?.canvasTick += 1  // the transcript keeps its newest reply in view as the panel changes
    }
    /// The look, the app's theme and the motion setting, now: on each draw, and when any of them changes (Voice.look and
    /// thinkingMotion call it). The page also learns it's the canvas: no voice hints there.
    func retheme() {
        guard let c = core, nav?.ready == true else { return }
        web.appearance = c.voice.stageAppearance
        web.evaluateJavaScript("(s => { \(delegate.themeVars()) \(c.voice.look.vars) \(c.voice.motionVars) document.body.dataset.surface = 'canvas'; })(document.documentElement.style)")  // safety-ok: the app's own theme statements, as Voice.js() sends them
        pop?.retheme(core: c)
    }
    /// A new conversation: nothing of the last one stays, its cards (the page's history) included, nor a draw still waiting.
    func reset() {
        has = false; fresh = false; pending = []; height = Canvas.preferredHeight ?? Canvas.tallest; last = nil
        targets = StageTargets()  // the new page knows none of the old indexes
        if nav?.ready == true, let u = page("stage") { nav?.ready = false; web.loadFileURL(u, allowingReadAccessTo: u) }  // a draw meanwhile waits for the new page
    }
    private func fit() {
        guard nav?.ready == true, has, !collapsed else { return }
        if let h = Canvas.preferredHeight { height = h; return }  // you sized it: it stays that size
        let js = "(() => { const s = document.getElementById('s'); if (!s) return 0; if (s.classList.contains('frame')) return 280; const t = s.getBoundingClientRect().top, p = parseFloat(getComputedStyle(s).paddingBottom) || 24; return [...s.children].reduce((a, e) => Math.max(a, e.getBoundingClientRect().bottom - t), 0) + p; })()"
        web.evaluateJavaScript(js) { [weak self] h, _ in  // safety-ok: a constant expression, no data in it
            guard let self, let h = h as? Double, h > 0 else { return }
            self.height = min(Canvas.tallest, max(Canvas.shortest, CGFloat(h.rounded(.up)))); self.core?.canvasTick += 1
        }
    }
    private func flush() {
        guard let c = core, nav?.ready == true else { return }
        retheme()
        guard has, !pending.isEmpty else { return }
        web.callJS("stage.targets", [targets.update(c.pucks)])  // the workspaces its rows and chips link to (#14)
        web.callJS("stage.refs", [refStatus(c.pucks)])  // the snapshot's MRs as chips: a table's refs say their status
        pending.forEach { web.callJS($0.0, $0.1) }; pending = []
        fit()
    }
    /// Copy Markdown (#14): the latest card as Markdown on the clipboard. False when there's nothing to copy.
    @discardableResult func copyMarkdown() -> Bool {
        let md = markdown
        guard !md.isEmpty else { return false }
        NSPasteboard.general.clearContents(); NSPasteboard.general.setString(md, forType: .string)
        Diag.event("action", ["cmd": "canvas_copy"])
        return true
    }
    /// Pop out (#14): the latest card in a floating window of its own, the same page and look; one window, brought up to date.
    func popOut() {
        guard let c = core, let last else { return }
        let p = pop ?? CanvasPopout(onClose: { [weak self] in self?.pop = nil })
        pop = p
        p.show(last.f, last.arg, core: c, targets: targets)
        Diag.event("action", ["cmd": "canvas_popout"])
    }
}
/// Drags the canvas between its shortest and the tallest it can be dragged to, on whole points.
func canvasHeight(_ h: CGFloat) -> CGFloat { min(Canvas.tallestDragged, max(Canvas.shortest, h.rounded())) }

/// The canvas's card in its own floating window (#14): a fresh stage page with no message handlers, like the canvas's own,
/// drawn once with the card and the workspaces its links go to (its own copy of the list, so its indexes stay its own).
final class CanvasPopout: NSObject, NSWindowDelegate {
    private var window: NSPanel?, web: WKWebView?, nav: Voice.StageNav?, targets = StageTargets()
    private let onClose: () -> Void
    init(onClose: @escaping () -> Void) { self.onClose = onClose }
    func show(_ f: String, _ arg: Any, core c: Core, targets t: StageTargets) {
        targets = t
        let w = window ?? makeWindow(core: c)
        let keys = targets.update(c.pucks), theme = "(s => { \(delegate.themeVars()) \(c.voice.look.vars) \(c.voice.motionVars) document.body.dataset.surface = 'canvas'; })(document.documentElement.style)"
        let draw = { [weak self, weak c] in
            guard let self, let c, let web = self.web else { return }
            web.appearance = c.voice.stageAppearance
            web.evaluateJavaScript(theme)  // safety-ok: the app's own theme statements, as Canvas.retheme sends them
            web.callJS("stage.targets", [keys]); web.callJS("stage.refs", [refStatus(c.pucks)]); web.callJS(f, [arg])
        }
        if nav?.ready == true, let u = page("stage") { nav?.loaded = draw; nav?.ready = false; web?.loadFileURL(u, allowingReadAccessTo: u) }  // a clean page: only this card
        else { nav?.loaded = draw }
        w.makeKeyAndOrderFront(nil)
    }
    private func makeWindow(core c: Core) -> NSPanel {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        UITestServer.installErrorCollector(cfg)
        let u = page("stage"), n = Voice.StageNav(u)
        n.ws = { [weak self, weak c] a, i in guard let self else { return }; c?.stageAct(a, self.targets.name(i)) }
        let v = WKWebView(frame: .zero, configuration: cfg)  // no message handlers: nothing on it can reach the app
        v.navigationDelegate = n; v.uiDelegate = n
        v.setValue(false, forKey: "drawsBackground")
        let w = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 560, height: 460), styleMask: [.titled, .closable, .resizable, .miniaturizable, .utilityWindow],
                        backing: .buffered, defer: false)
        w.title = "Canvas"; w.isFloatingPanel = true; w.hidesOnDeactivate = false; w.isReleasedWhenClosed = false
        w.backgroundColor = dsDynamic(DS.Palette.bgSurface); w.minSize = NSSize(width: 320, height: 200)
        w.contentView = v; w.delegate = self
        if !w.setFrameUsingName("canvas-popout") { w.center() }
        w.setFrameAutosaveName("canvas-popout")
        window = w; web = v; nav = n
        if let u { v.loadFileURL(u, allowingReadAccessTo: u) }
        return w
    }
    func retheme(core c: Core) {
        guard nav?.ready == true, let web else { return }
        web.appearance = c.voice.stageAppearance
        web.evaluateJavaScript("(s => { \(delegate.themeVars()) \(c.voice.look.vars) \(c.voice.motionVars) document.body.dataset.surface = 'canvas'; })(document.documentElement.style)")  // safety-ok: the app's own theme statements, as Canvas.retheme sends them
    }
    func windowWillClose(_ notification: Notification) {
        web?.navigationDelegate = nil; web?.uiDelegate = nil
        window = nil; web = nil; nav = nil
        onClose()
    }
}

/// Settings ▸ Thinking visual's choices, in its order: stage.html's VISUALS ids (sent as data-visual) and their names.
enum ThinkingVisual: String, CaseIterable {
    case phyllotaxis, murmuration, sieve, contour, flow
    var name: String {
        switch self {
        case .phyllotaxis: return "Phyllotaxis"
        case .murmuration: return "Murmuration"
        case .sieve: return "Prime sieve"
        case .contour: return "Contour lines"
        case .flow: return "Flow field"
        }
    }
}
