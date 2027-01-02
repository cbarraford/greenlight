import AppKit
import AVFoundation
import Carbon
import Combine
import Foundation
import Speech
import WebKit

/// Voice mode session coordinator. Owns published UI state, stage WebView coordination, multi-window arbitration,
/// push-to-talk, and session start/stop. Audio engine/tap/playback live in `VoiceAudioPipeline.swift`;
/// speech recognition, turn buffering, and Live call routing live in `SpeechTurnEngine.swift`.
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
                else { stageNav?.appendStyle(look.vars) }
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
            if stageNav?.ready == true { stageWeb.evaluateJavaScript(motionVars) } else { stageNav?.appendStyle(motionVars) }  // safety-ok: a hardcoded on/off
            core?.canvas.retheme()  // the chat canvas too (#208)
        }
    }
    var stageQueued: String? { stageNav?.queuedSummary }  // the call waiting for the stage page to load (VoiceTests)
    /// The stage's side of thinkingMotion: data-motion on its root, which it reads as each wait begins (and mid-thought).
    /// Its visual first (one of ThinkingVisual's fixed ids), so a call still ends on the motion setting.
    var motionVars: String { "document.documentElement.dataset.visual = '\(thinkingVisual.rawValue)'; " + (thinkingMotion ? "document.documentElement.dataset.motion = 'on';" : "document.documentElement.dataset.motion = 'off';") }
    /// Settings ▸ Thinking visual: what the stage draws while Chief works (stage.html's VISUALS, sent as data-visual with motionVars).
    /// An unknown saved id is Phyllotaxis.
    @Published var thinkingVisual = ThinkingVisual(rawValue: ud.string(forKey: "thinkingVisual") ?? "") ?? .phyllotaxis {
        didSet {
            ud.set(thinkingVisual.rawValue, forKey: "thinkingVisual")
            spread(\.thinkingVisual)
            if stageNav?.ready == true { stageWeb.evaluateJavaScript(motionVars) } else { stageNav?.appendStyle(motionVars) }  // safety-ok: fixed enum ids
            core?.canvas.retheme()
        }
    }
    @Published var transcript = false {  // the chat instead of the stage
        didSet { if !transcript, on { pushVoiceFX(force: true) } }
    }
    @Published var speaking = 0 {  // speech buffers queued and not yet played
        didSet {
            guard (oldValue > 0) != (speaking > 0) else { return }
            audioTap.setVoiceOut(speaking > 0)
            pushVoiceFX(force: true)
        }
    }
    @Published var fallback = ""  // why Apple's voice is standing in for the chosen one ("" when it isn't)
    var toldFallback = ""  // the reason the chat was last told, so each is said once
    var claimedAt = 0.0  // when this app's voice mode started, for voiceYields (another Greenlight starting later takes over)
    var bargeIn: Bool { ud.object(forKey: "voiceBargeIn") as? Bool ?? true }
    var pause: Double { ud.object(forKey: "voicePause") as? Double ?? 0.75 }  // seconds of quiet that end your turn; hardware and rooms differ
    var engine = AVAudioEngine()  // replaced by freshEngine() after a start that failed
    let player = AVAudioPlayerNode()
    lazy var appleSpeech = AppleSpeech(format: speechFormat, voice: Voice.best) { [weak self] buf, end, g in self?.play(buf, end: end, g) }
    let speechFormat = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!, micFormat = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
    let rec = SFSpeechRecognizer(locale: Locale(identifier: "en-US"))
    let audioTap = VoiceAudioTapState()
    var audioPins = VoiceAudioPinState()
    var request: SFSpeechAudioBufferRecognitionRequest? {
        get { audioTap.request }
        set { audioTap.request = newValue }
    }
    var task: SFSpeechRecognitionTask?, endTurn: DispatchWorkItem?
    var words = Transcript(), quickFails = 0  // Apple's recognizer: this request's utterances so far, and its failures in a row (keepsFailing)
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
    /// Settings ▸ Echo cancellation. Off skips macOS's voice processing, which is reported to turn the mic down for every other app
    /// recording it and to keep what voice mode plays out of a screen recording. Then Chief can't be talked over.
    var echoCancel: Bool { ud.object(forKey: "voiceEcho") as? Bool ?? true }
    var echoOn = true  // echoCancel as this voice mode started: a restart (a headset in or out) mustn't change it under a running unit
    var mutes = 0  // each mute bumps it: a hand-off scheduled before one is dropped
    var said = 0, lastSpoken = "", lastHeard = "", lines = [String](), gen = 0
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
    var lastDelegation: String?  // kept across tab switches so consecutive OpenAI GPT-Live tab switches can still send switch notices without allowing old-tab playback
    var tabSwitchGen = 0  // incremented on every chat tab switch so delayed pre-switch OpenAI hand-offs cannot consume speech from the new tab
    var liveDrop = false  // you said stop: what it was still saying isn't played
    var liveTurnOpen = false  // Gemini Live is mid-turn (between first audible chunk and turnDone/interrupted)
    var livePendingReads = [(seq: Int, call: String)]()  // Gemini Live read batches sent and waiting to open their turn (FIFO)
    var quietFor = 0.0, newCaption = true, toldLive = Set<String>()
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
    var handOffDelay = 0.10  // how long handOffSoon waits for trailing input transcription (up to 3 tries)
    var awaitTimeout = 8.0  // how long send() waits for Gemini/GPT-Live's transcript cue before flushing the next batch
    /// Schedules the post-playback echo-tail callback in `liveTurnDone()`; overridable in tests to avoid wall-clock races.
    var scheduleLiveTail: (Double, @escaping () -> Void) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }
    var lastResume = Date.distantPast  // when a close last sent it to a new connection: another close within a minute ends voice mode
    static let best: AVSpeechSynthesisVoice? = {
        let en = AVSpeechSynthesisVoice.speechVoices().filter { $0.language.hasPrefix("en") }
        let rank = { (v: AVSpeechSynthesisVoice) in (v.quality.rawValue, v.language == "en-US" ? 1 : 0) }
        return en.first { $0.identifier == ud.string(forKey: "voiceName") } ?? en.max { rank($0) < rank($1) } ?? AVSpeechSynthesisVoice(language: "en-US")
    }()

    /// Voice mode has the floor: Chief saying something (queued lines count before they play) or you mid-sentence; Core.carryOn waits.
    /// GPT-Live's `heard` waits for a hand-off that may never come (a cough, a transcript trailing it): 10 s quiet, it stops holding.
    var holdsFloor: Bool {
        on && (speaking > 0 || !lines.isEmpty || awaiting != nil || !liveBuf.isEmpty || (!heard.isEmpty && (!isLive || Date().timeIntervalSince(lastIn) < 10)))
    }

    final class StageNav: NSObject, WKNavigationDelegate, WKUIDelegate {  // the chat's canvas (#208) uses it too
        enum QueuedOp {
            case call(theme: String, fn: String, args: [Any])
            case style(String)
        }
        let stageURL: URL?
        var ready = false, queued = [QueuedOp](), flushedQueue = false
        init(_ u: URL?) { stageURL = u }
        func appendStyle(_ js: String) {
            if !queued.isEmpty { queued.append(.style(js)) }
        }
        var queuedSummary: String? {
            guard !queued.isEmpty else { return nil }
            return queued.map { op in
                switch op {
                case .call(let theme, let fn, let args):
                    let a = (try? JSONSerialization.data(withJSONObject: args)).flatMap { String(data: $0, encoding: .utf8) } ?? "[]"
                    return "\(theme); \(fn)(...\(a))"
                case .style(let s):
                    return s
                }
            }.joined(separator: ";\n")
        }
        var loaded: (() -> Void)?  // a fresh page (the first, or one WebKit reloaded) has none of what was sent to the last
        func webView(_ w: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) { ready = false }
        func webView(_ w: WKWebView, didFinish navigation: WKNavigation!) {
            // Blanking a hidden Canvas loads about:blank; never mark the stage ready or flush queued cards into a blank document.
            guard let expectedPath = stageURL?.path, w.url?.scheme == "file", w.url?.path == expectedPath else {
                ready = false
                return
            }
            ready = true
            flushedQueue = !queued.isEmpty
            if !queued.isEmpty {
                let items = queued; queued = []
                var lastTheme = ""
                for item in items {
                    switch item {
                    case .call(let theme, let fn, let args):
                        if theme != lastTheme {
                            w.evaluateJavaScript(theme)  // safety-ok: app-generated theme CSS variable statements only
                            lastTheme = theme
                        }
                        w.callJS(fn, args)
                    case .style(let css):
                        w.evaluateJavaScript(css)  // safety-ok: app-generated look/motion variable statement only
                    }
                }
            }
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
    private var lastStageTheme = ""
    private(set) var stageWebLoaded = false
    /// Returns `stageWeb` only if already instantiated, so passive probes never force-create a hidden WebView.
    var loadedStageWeb: WKWebView? { stageWebLoaded ? stageWeb : nil }
    lazy var stageWeb: WKWebView = {  // no message handlers: nothing on the stage can reach the app
        stageWebLoaded = true
        let u = page("stage")
        let nav = StageNav(u); stageNav = nav
        nav.option = { [weak self] i in self?.pickOption(i) }
        nav.ws = { [weak self] a, i in guard let self, self.on else { return }; self.core?.stageAct(a, self.targets.name(i)) }
        nav.loaded = { [weak self] in guard let self else { return }; self.lastStageTheme = ""; if self.stageNav?.flushedQueue != true { self.targets = StageTargets() }; self.targetsSent = nil; self.refsSent = nil; if let c = self.core { self.refs(c.pucks) }; if self.on { self.pushVoiceFX(force: true) } }  // the chips and reactive state again (#208)
        return StageWebViewFactory.make(url: u, nav: nav, appearance: stageAppearance)
    }()

    func js(_ f: String, _ args: [Any]) {
        guard JSONSerialization.isValidJSONObject(args) else { return }
        let theme = stageThemeScript(themeVars: delegate.themeVars(), look: look, motionVars: motionVars)
        _ = stageWeb
        if stageNav?.ready == true {
            if theme != lastStageTheme {
                lastStageTheme = theme
                stageWeb.evaluateJavaScript(theme)  // safety-ok: app-generated theme CSS variable statements only
            }
            stageWeb.callJS(f, args)
        } else {
            stageNav?.queued.append(.call(theme: theme, fn: f, args: args))  // every call waits for the page, in order: the MR chips' map too (#208)
        }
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
    func board(_ pucks: [[String: Any]], first: Bool = false) {  // the window's projects only (dwimScopedPucks), as Chief's BOARD
        guard on, idleStage, core?.run == nil else { return }
        let listen: [Any] = ["Listening", "Say something, or “goodbye” to stop."]
        if let b = idleBoard(dwimScopedPucks(pucks, core?.scope())) { if boardUp { js("stage.spec", [b]) } else { put("stage.spec", [b], by: "app") }; boardUp = true }  // the trail: when it comes, not each snapshot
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
        let finishAuth: (Bool, Bool) -> Void = { [weak self] ok, speechOk in
            DispatchQueue.main.async {
                guard let self, g == self.startGen else { return }
                guard !self.on, !Voice.dictating else { self.starting = false; return }
                guard ok, speechOk else {
                    self.starting = false
                    self.core?.msgs.append(Msg(.note, "Voice mode needs Microphone and Speech Recognition: System Settings → Privacy & Security → Greenlight."))
                    return
                }
                self.isLive = live; self.echoOn = self.echoCancel; if let api { self.live.api = api }
                LivePreview.existing?.stop()  // a voice preview would talk over voice mode
                if self.staleEngine { self.freshEngine(); self.staleEngine = false }
                do { try self.startEngine() } catch {
                    // The first start often fails with AVAudio -10875 (kAudioUnitErr_FailedInitialization): the voice-processing unit
                    // didn't initialize. Retrying the same engine fails the same way, because enabling voice processing again does nothing
                    // and the failed unit stays. A second click worked because stopping turned voice processing off. So each retry gets a
                    // new engine with its own voice-processing unit, and one click is enough.
                    liveLog.error("voice: audio start \(attempt + 1, privacy: .public) failed: \(String(describing: error), privacy: .public)")
                    self.freshEngine()
                    if attempt < Self.startRetries.count && (error as NSError).domain != "Voice" {  // not when there's no mic: no retry finds one
                        return DispatchQueue.main.asyncAfter(deadline: .now() + Self.startRetries[attempt]) { [weak self] in
                            self?.start(attempt: attempt + 1, gen: g)
                        }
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
            }
        }
        AVCaptureDevice.requestAccess(for: .audio) { ok in
            if live { finishAuth(ok, true) } else { SFSpeechRecognizer.requestAuthorization { st in finishAuth(ok, st == .authorized) } }
        }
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
    static let pttTail = 0.20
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
        audioTap.setMicOff(m, clearRequest: m)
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
        startGen += 1; starting = false; quickFails = 0  // and any start still retrying
        holding = false; pttGen += 1
        hush(); clearStatus(); endStream(); instantUp = false  // a send still on its way doesn't land on the next voice mode's stage
        voiceFxState = ""; voiceFxEnergy = -1
        if stageWebLoaded && stageNav?.ready == true { stageWeb.callJS("stage.voice", ["off", 0]) }
        live.close(); liveUp = false; delegation = nil; lastDelegation = nil; forgetCalls()
        endTurn?.cancel()
        task?.cancel(); task = nil
        audioTap.reset()
        micMuted = false; live.mute(false)
        engine.stop()
        if inputTapped { engine.inputNode.removeTap(onBus: 0); inputTapped = false }
        if mixerTapped { engine.mainMixerNode.removeTap(onBus: 0); mixerTapped = false }
        if vp { try? engine.inputNode.setVoiceProcessingEnabled(false); vp = false }
        if pinned { staleEngine = true }  // the next start gets a new engine, on the defaults unless something's picked then
        on = false; transcript = false; ending = false
        heard = ""; caption = ""
        meter.you = meter.you.map { _ in 0 }; meter.chief = meter.chief.map { _ in 0 }
        LivePreview.existing?.voiceModeEnded()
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
