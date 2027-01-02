import AppKit
import AVFoundation
import Carbon
import Combine
import CoreAudio
import CryptoKit
import Network
import Security
import Speech
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications
import WebKit

final class Core: ObservableObject {
    /// 0: the main chat. n > 0: a second Greenlight Center window's own Chief (chat.py's CHAT_DIR chat-<n>, its own transcript and questions).
    let session: Int
    var executor: RemoteExecutor
    let settings: AppSettings
    let telemetry: TelemetryStore
    let dwimStore = DwimStore()
    let transcriptFile: URL, questionsURL: URL
    struct ChatScrollSnap: Codable, Equatable {
        var top: Double
        var frac: Double
    }
    static func draftKey(_ session: Int) -> String { session == 0 ? "chatDraft" : "chatDraft-\(session)" }
    var draftKey: String { Core.draftKey(session) }
    static func scrollKey(_ session: Int) -> String { session == 0 ? "chatScroll" : "chatScroll-\(session)" }
    var scrollKey: String { Core.scrollKey(session) }
    var savedScroll: ChatScrollSnap?

    init(session: Int = 0, executor: RemoteExecutor = defaultExecutor, settings: AppSettings = .shared, telemetry: TelemetryStore = .shared) {
        self.session = session
        self.executor = executor
        self.settings = settings
        self.telemetry = telemetry
        _vimMode = Published(initialValue: settings.vimStart)
        _chatOut = Published(initialValue: ud.bool(forKey: Core.chatOutKey(session)))
        _input = Published(initialValue: ud.string(forKey: Core.draftKey(session)) ?? "")
        savedScroll = ud.data(forKey: Core.scrollKey(session)).flatMap { try? JSONDecoder().decode(ChatScrollSnap.self, from: $0) }
        transcriptFile = session == 0 ? transcript : support.appendingPathComponent("transcript-\(session).json")
        questionsURL = session == 0 ? questionsFile : support.appendingPathComponent("questions-\(session).json")
        dwimStore.core = self
        chromeLook.name = settings.name
        chromeLook.look = settings.look
        msgs = ((try? JSONDecoder().decode([Msg.Saved].self, from: Data(contentsOf: transcriptFile)))?.map(Msg.init)) ?? msgs
        if session == 0 && ud.string(forKey: "model") == "gemini-4-neon" {
            ud.set("gemini-4-neon-medium", forKey: "model")
            if settings.model == "gemini-4-neon" { settings.model = "gemini-4-neon-medium" }
            msgs.append(Msg(.note, "Gemini chat now uses agy, which starts a new conversation. Your earlier Gemini CLI conversation remains available by selecting Gemini CLI."))
            try? FileManager.default.createDirectory(at: transcriptFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(msgs.suffix(300).map(\.saved)).write(to: transcriptFile, options: .atomic)
        }
        let loaded = (try? JSONDecoder().decode([Question].self, from: Data(contentsOf: questionsURL))) ?? []
        _questions = Published(initialValue: loaded)  // not through didSet: loading isn't a change, so a file that didn't decode stays as it was
        launchPending = Set(loaded.filter { $0.sending != nil }.map(\.id))
        context = ud.integer(forKey: meterKeys.context); window = ud.integer(forKey: meterKeys.window)
        bindSettings()
        DispatchQueue.main.async { [weak self] in self?.resumeTurn() }  // a reply that was running when the app quit
    }

    private func bindSettings() {
        settings.objectWillChange.sink { [weak self] _ in self?.objectWillChange.send() }.store(in: &subs)
        settings.modelDidChange.sink { [weak self] oldValue, newValue in
            guard let self, harnessOf(newValue) != harnessOf(oldValue) else { return }
            if !self.isClaude {
                self.expireApprovals(as: "expired_harness", save: false, only: { card in
                    card.approvals.contains { $0.needsClaude && $0.engine == nil }
                })
            }
            self.approvalsRev &+= 1  // the issuing provider may now be selected
            self.msgs.append(Msg(.note, "\(self.modelName) will continue with recent exchanges from this chat."))
            self.context = 0; self.window = 0; self.run?.meterStale = true  // the meter was the other harness's: tokens only until this one reports
            if self.run == nil && !self.hasPendingApproval { self.next() }
        }.store(in: &subs)
        settings.verboseDidChange.sink { [weak self] on in
            guard let self else { return }
            if !on { self.feed.clear() }
            self.fedFrom = nil
        }.store(in: &subs)
        settings.nameDidChange.sink { [weak self] v in self?.chromeLook.name = v }.store(in: &subs)
        settings.lookDidChange.sink { [weak self] v in self?.chromeLook.look = v }.store(in: &subs)
        settings.vimDidChange.sink { [weak self] _ in
            guard let self else { return }
            self.vimKeys.mode = self.settings.vimStart
        }.store(in: &subs)
        settings.roundTimesDidChange.sink { [weak self] _ in
            self?.deskCaughtUp = true
            self?.briefCaughtUp = true
        }.store(in: &subs)
        settings.awayHoursDidChange.sink { [weak self] in self?.flushAwayHeld() }.store(in: &subs)
        settings.awayHoursDidChange.debounce(for: .seconds(1), scheduler: DispatchQueue.main).sink { [weak self] in self?.shareAway() }.store(in: &subs)
    }
    /// Set when the app quits: its ssh processes end, but their turns go on (chat.py runs each in its own session).
    static var quitting = false
    static var refollowDelay = 2.0  // seconds before following a dropped turn again (tests: 0)
    /// This chat's running turn in UserDefaults, {id, question, watch, checkIn, host}: kept until its reply, so a relaunch follows it.
    var pendingKey: String { session == 0 ? "pendingTurn" : "pendingTurn-\(session)" }
    /// A turn the app gave up on while it still ran on the host: apart from pendingKey, which the next send takes over.
    var lostKey: String { session == 0 ? "lostTurn" : "lostTurn-\(session)" }
    var pendingTurnsKey: String { session == 0 ? "pendingTurns" : "pendingTurns-\(session)" }
    var lostTurnsKey: String { session == 0 ? "lostTurns" : "lostTurns-\(session)" }
    /// This chat's context meter in UserDefaults: the main chat keeps the old keys, a second window's chat has its own.
    var meterKeys: (context: String, window: String) { session == 0 ? ("context", "window") : ("context-\(session)", "window-\(session)") }
    /// Shared Chief chat tabs on `chatHost` (primary window syncs with host `chat-tabs.json`; secondary L1 windows keep window-local tabs).
    @Published var tabs: [ChatTabInfo] = [ChatTabInfo.mainDefault()]
    @Published var activeTabID: String = ChatTabInfo.mainID
    @Published var tabsRev = 0
    @Published var addingTab = false
    @Published var closingTabIDs: Set<String> = []
    var hostTabs: [String: [ChatTabInfo]] = [:]
    var activeTabByHost: [String: String] = [:]
    var tabSelectSeqByHost: [String: Int] = [:]
    var tabsRevByHost: [String: Int] = [:]
    var syncedTabHosts: Set<String> = []
    var reorderInFlightByHost: Set<String> = []
    var pendingReorderByHost: [String: ([ChatTabInfo], [ChatTabInfo], Int)] = [:]
    var tabStates: [String: ChatTabState] = [:]
    var localNextTab = 1
    var switchingTabs = false
    var onSecondaryTabsChanged: () -> Void = {}

    /// The host this Chief runs on: the default server (`host`), or `"local"` for a project that needs the Mac.
    @Published var chatHost: String = host { didSet { questionCache = nil } }
    let chromeLook = ChromeLook()
    private(set) var questionsRev = 0
    private(set) var approvalsRev = 0
    private(set) var pucksRev = 0
    var closed = false  // true once closeL1 tears down a second window's Core, so in-flight deliver() callbacks fall back to greenlight
    private var shownCache: [Msg]?
    var questionCache: [UUID: Question]?
    let persistQ = DispatchQueue(  // internal: a test queues an older write on it
       label: "greenlight.persist", qos: .utility)
    var transcriptSaveWork: DispatchWorkItem?
    private var questionsSaveWork: DispatchWorkItem?
    var draftSaveWork: DispatchWorkItem?
    var scrollSaveWork: DispatchWorkItem?
    func chief(on h: String, tab: String? = nil) -> String { chatCmdFor(session: session, tab: tab ?? activeTabID, on: h) }
    var chief: String { chief(on: chatHost) }
    var light: ([String], Bool) -> Void = { delegate.pick($0, open: $1) }  // the hexes a reply is about, lit in this chat's dashboard; true: open the lone one's card
    var browse: (URL) -> Void = { NSWorkspace.shared.open($0) }  // Chief's [open: URL]: a forge page in the default browser
    var openConsole: (String) -> Void = { delegate.toConsole($0) }  // Chief's [console: …]: that terminal tab, in front
    /// Chief's `pane.py app …` / `on HOST …`, done now, mid-reply; the answer goes back to it.
    var basementUI: (ChiefAsk, @escaping ([String: Any]) -> Void) -> Void = { delegate.chiefUI($0, from: delegate.window, done: $1) }
    var subs = Set<AnyCancellable>()
    lazy var voice: Voice = { let v = Voice(); v.core = self; return v }()
    lazy var canvas: Canvas = { let c = Canvas(); c.core = self; return c }()  // typed chat's canvas (#208)
    @Published var stepInView: String?  // the step just picked on a line map (PickedStep.place): the transcript scrolls to it
    /// Puts away the step picked on the active run's line map; true if it was in view (another look may have taken the map's place).
    @discardableResult
    func clearPickedStep() -> Bool {
        guard let r = run, let i = r.picked else { return false }
        r.picked = nil; stepInView = nil
        return r.steps.indices.contains(i) && RunLook.of(r.steps, now: now, mono: voice.look.id == "phosphor") == .line
    }
    @Published var canvasTick = 0  // the canvas drew, resized or folded: the transcript scrolls to its newest reply
    @Published var attached: [Attached] = []
    @Published var offer: [RunwayOffer] = []  // what Chief offers to take to the Runway (RunwayOffer.swift), and what you unticked
    @Published var offerOff: Set<String> = []
    var sendRaw = ""  // the "send …" the page is reading, as typed
    var offerSaid: [String: UUID] = [:], runwaySendTab: [String: (tab: String, origin: String)] = [:], sendLit = false, sendAsking: String?, sendOpen: UUID?, offerAsking = false  // sendAsking: the "send …" the page is reading now, sendOpen: the question open at its Return; offerAsking: the card's Send, until the page answers
    var board: (() -> DashboardJS?)?  // this window's page
    var unattach: ((String) -> Void)?  // tells the dashboard to empty that dock slot
    @Published var msgs: [Msg] = [Msg(.note, "Ask me anything about your workspaces.")] {  // init reads the transcript
        didSet {
            shownCache = nil
            questionCache = nil
            if !switchingTabs { saveTranscript() }
        }
    }
    /// The conversation without the transcript's greeting note: the chat's empty state says it (the chat and voice mode's transcript).
    var shown: [Msg] {
        if let c = shownCache { return c }
        let s = msgs.filter { !($0.role == .note && $0.text.hasPrefix("Ask me anything")) }
        shownCache = s
        return s
    }
    private func saveTranscript() {  // coalesced off-main write (sync under --unittest so tests read immediately)
        let snapshot = msgs.suffix(300).map(\.saved)
        let url = currentTranscriptFile()
        if unittest {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(snapshot).write(to: url, options: .atomic)
            return
        }
        transcriptSaveWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.transcriptSaveWork = nil
            let latest = self.msgs.suffix(300).map(\.saved)
            self.persistQ.async {
                try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? JSONEncoder().encode(latest).write(to: url, options: .atomic)
            }
        }
        transcriptSaveWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }
    /// What questions.json keeps: every open question and every answer still sending (#643: a relaunch reconciles it), plus the 20 newest other answers.
    static func persisted(_ qs: [Question]) -> [Question] {
        let kept = { (q: Question) in q.answer == nil || q.sending != nil }
        return (qs.filter(kept) + qs.filter { !kept($0) }.suffix(20)).sorted { $0.ts < $1.ts }
    }
    private var questionsChanged = false  // the quit flush writes questions.json only then: one that didn't load is never replaced by []
    private func saveQuestions() {
        questionsChanged = true
        let url = questionsURL
        if unittest {
            try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            try? JSONEncoder().encode(Self.persisted(questions)).write(to: url, options: .atomic)
            return
        }
        questionsSaveWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.questionsSaveWork = nil
            let latest = Self.persisted(self.questions)
            self.persistQ.async {
                try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
                try? JSONEncoder().encode(latest).write(to: url, options: .atomic)
            }
        }
        questionsSaveWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }
    func flushPersistence() {
        persistQ.sync {}  // first: an older write still queued there must not land over this final snapshot (#643: a sending mark)
        if let w = transcriptSaveWork {
            w.cancel(); transcriptSaveWork = nil
            let latest = msgs.suffix(300).map(\.saved)
            let url = currentTranscriptFile()
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(latest).write(to: url, options: .atomic)
        }
        questionsSaveWork?.cancel(); questionsSaveWork = nil
        if questionsChanged {  // whether or not a save is pending: the queue's last write may be older
            try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            try? JSONEncoder().encode(Self.persisted(questions)).write(to: questionsURL, options: .atomic)
        }
        settings.flushSent()
        if let w = draftSaveWork {
            w.cancel(); draftSaveWork = nil
            writeDraftNow()
        }
        if let w = scrollSaveWork {
            w.cancel(); scrollSaveWork = nil
            writeScrollNow()
        }
        persistQ.sync {}
    }
    func cancelPendingDraftAndScrollSaves() {
        draftSaveWork?.cancel(); draftSaveWork = nil
        scrollSaveWork?.cancel(); scrollSaveWork = nil
    }
    private func writeDraftNow() {
        let dk = tabDraftKey(for: activeTabID, on: chatHost)
        if input.isEmpty { ud.removeObject(forKey: dk) } else { ud.set(input, forKey: dk) }
    }
    private func saveDraft() {
        guard !switchingTabs else { return }
        if unittest || input.isEmpty {
            draftSaveWork?.cancel(); draftSaveWork = nil
            writeDraftNow()
            return
        }
        draftSaveWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.draftSaveWork = nil
            self.writeDraftNow()
        }
        draftSaveWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: w)
    }
    private func writeScrollNow() {
        let sk = tabScrollKey(for: activeTabID, on: chatHost)
        if let s = savedScroll, let d = try? JSONEncoder().encode(s) { ud.set(d, forKey: sk) }
        else { ud.removeObject(forKey: sk) }
    }
    func setChatScroll(top: Double, maxY: Double, atBottom: Bool) {
        let next: ChatScrollSnap? = (atBottom || maxY <= 2) ? nil : ChatScrollSnap(
            top: max(0, top.rounded()),
            frac: max(0, min(1, top / maxY))
        )
        guard next != savedScroll else { return }
        savedScroll = next
        if unittest { writeScrollNow(); return }
        scrollSaveWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.scrollSaveWork = nil
            self.writeScrollNow()
        }
        scrollSaveWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2, execute: w)
    }
    static let approvalTTL: TimeInterval = 3600  // matches chat.py APPROVAL_TTL
    /// A reply's choices still open in this chat, asked since you last did anything here: the chat is already asking you,
    /// so the idle check-in doesn't ask the same thing again. One asked before your last action doesn't hold it.
    var hasOpenChatQuestion: Bool { openChatQuestion.map { $0.ts > lastActive } ?? false }
    func isPendingApproval(_ m: Msg, at now: Date = Date()) -> Bool {
        m.decided == nil && !m.approvals.isEmpty && (m.approvalsAt.map { now.timeIntervalSince($0) < Self.approvalTTL } ?? true)
    }
    var hasPendingApproval: Bool {
        let now = Date()
        return msgs.contains { isPendingApproval($0, at: now) }
    }
    func pendingApprovalCount(at now: Date = Date()) -> Int {
        msgs.reduce(0) { $0 + (isPendingApproval($1, at: now) ? 1 : 0) }
    }
    @discardableResult
    func expireStaleApprovals(now: Date = Date()) -> Bool {
        var changed = false
        for o in msgs where o.decided == nil && !o.approvals.isEmpty {
            if let at = o.approvalsAt, now.timeIntervalSince(at) >= Self.approvalTTL {
                o.decided = "expired_ttl"; changed = true
            }
        }
        if changed { approvalsRev &+= 1; saveTranscript() }
        return changed
    }
    private func expireApprovals(as reason: String = "expired", save: Bool = true, only: (Msg) -> Bool = { _ in true }) {
        var changed = false
        for o in msgs where o.decided == nil && !o.approvals.isEmpty && only(o) { o.decided = reason; changed = true }
        if changed { approvalsRev &+= 1; if save { saveTranscript() } }
    }
    @Published var run: Run?
    @Published var queue: [Queued] = []
    /// spoken: a voice-mode turn. It takes the tray's files (and refusals) when said; waits: files were still being read then, so it takes
    /// the tray's files when it goes, and holds until they're read.
    struct Queued { let text: String; var shown: String? = nil; var files: [ChatFile] = []; var spoken = false, waits = false; var refused: [String] = []; var note = ""; var on: String? = nil; var call: String? = nil; var answering: Answering? = nil; var display: String { shown ?? text } }  // note: for Chief, not shown; on: a host other than chatHost; call: Run.handOff
    @Published var files: [ChatFile] = []  // attached in the composer, sent with the next message
    @Published var fileNote = ""  // why the last file didn't attach; clears itself
    @Published var dropping = false  // files dragged over the chat
    @Published private var readingByTab = [String: Int]()  // per-(host, tab) files being read off the main thread; Send and spoken turns wait for their own tab
    var reading: Int { readingCount(forTab: activeTabID, on: chatHost) }
    func readingCount(forTab tabID: String, on originHost: String) -> Int {
        readingByTab[tabStateKey(tabID, on: originHost)] ?? 0
    }
    private func adjustReading(_ delta: Int, tab: String, origin: String) {
        guard delta != 0 else { return }
        let key = tabStateKey(tab, on: origin)
        let clamped = max(0, readingCount(forTab: tab, on: origin) + delta)
        readingByTab[key] = clamped == 0 ? nil : clamped
        if clamped == 0 { next(forTab: tab, on: origin) }
    }
    let reader = DispatchQueue(label: "greenlight.attach", qos: .userInitiated)  // one at a time: files land in the order they came
    func attach(_ urls: [URL]) { read { urls.map(chatFile(at:)) } }
    func attach(_ data: Data, name: String) { read { [chatFile(data, name: name)] } }
    private func read(_ work: @escaping () -> [(file: ChatFile?, error: String?)]) {
        let originHost = chatHost, originTab = activeTabID
        adjustReading(1, tab: originTab, origin: originHost)
        reader.async { [weak self] in
            let rs = work()
            DispatchQueue.main.async {
                rs.forEach { self?.add($0, toTab: originTab, on: originHost) }
                self?.adjustReading(-1, tab: originTab, origin: originHost)
            }
        }  // added before the count drops: a turn waiting on it goes then
    }
    private func add(_ r: (file: ChatFile?, error: String?), toTab tabID: String? = nil, on originHost: String? = nil) {
        let targetTab = tabID ?? activeTabID, targetHost = originHost ?? chatHost
        if !isActiveTab(targetTab, on: targetHost) {
            guard !closed, tabExists(targetTab, on: targetHost), let bg = tabStates[tabStateKey(targetTab, on: targetHost)] else { return }
            guard let f = r.file else {
                let why = r.error ?? "That file couldn't be attached."
                bg.refused.append(why); bg.fileNote = why
                return
            }
            if bg.files.count >= ChatFile.maxFiles {
                let why = "\(f.name) wasn't attached: attach up to \(ChatFile.maxFiles) files at a time."
                bg.refused.append(why); bg.fileNote = why
                return
            }
            if bg.files.reduce(f.data.count, { $0 + $1.data.count }) > ChatFile.maxTotal {
                let why = "\(f.name) wasn't attached: these files come to more than \(byteSize(ChatFile.maxTotal))."
                bg.refused.append(why); bg.fileNote = why
                return
            }
            bg.files.append(f)
            bg.fileNote = ""; bg.refused.removeAll { $0.hasPrefix("\(f.name) ") }
            log(.chief, name, .status, "attached a file (\(ChatFile.kinds[f.kind]!), \(byteSize(f.data.count)))")
            return
        }
        guard let f = r.file else { return refuse(r.error ?? "That file couldn't be attached.") }
        if files.count >= ChatFile.maxFiles { return refuse("\(f.name) wasn't attached: attach up to \(ChatFile.maxFiles) files at a time.") }
        if files.reduce(f.data.count, { $0 + $1.data.count }) > ChatFile.maxTotal { return refuse("\(f.name) wasn't attached: these files come to more than \(byteSize(ChatFile.maxTotal)).") }
        files.append(f)
        fileNote = ""; refused.removeAll { $0.hasPrefix("\(f.name) ") }  // it's attached now
        log(.chief, name, .status, "attached a file (\(ChatFile.kinds[f.kind]!), \(byteSize(f.data.count)))")  // never its name's folder, never its contents
    }
    /// Files that didn't attach since the last message: shown, and in voice mode told to Chief with the next spoken turn, so it says so out loud.
    var refused: [String] = []
    private func refuse(_ why: String) { refused.append(why); fileSays(why) }
    func fileSays(_ s: String) {
        fileNote = s
        DispatchQueue.main.asyncAfter(deadline: .now() + 8) { [weak self] in if self?.fileNote == s { self?.fileNote = "" } }
    }
    /// The composer's +: an open panel on the chat's window (a sheet), any file; the check says which can't go.
    func pickFiles(_ win: NSWindow?) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = true; p.canChooseDirectories = false; p.canChooseFiles = true
        p.message = "Attach files for \(name): \(ChatFile.supported)"
        p.prompt = "Attach"
        if let win { p.beginSheetModal(for: win) { [weak self] r in if r == .OK { self?.attach(p.urls) } } }
        else { NSApp.activate(ignoringOtherApps: true); if p.runModal() == .OK { attach(p.urls) } }
    }
    /// What a drop or paste would attach: files, an app's promised files, or an image that isn't rich text's picture
    /// (a selection dragged from Pages or Word carries one: that's text, for the field).
    static func takes(_ pb: NSPasteboard) -> Bool {
        let t = Set(pb.types ?? [])
        return t.contains(.fileURL) || !t.isDisjoint(with: NSFilePromiseReceiver.readableDraggedTypes.map { NSPasteboard.PasteboardType($0) })
            || (!t.isDisjoint(with: [.png, .tiff]) && t.isDisjoint(with: [.rtf, .rtfd]))
    }
    /// Files or images dropped on the chat (or pasted): files by their URLs, else an image's data (a browser's), else files an app
    /// promises (Photos, Mail), received into a temporary folder that goes once they're read. False: nothing to attach.
    func dropped(_ pb: NSPasteboard) -> Bool {
        guard Core.takes(pb) else { return false }
        if let us = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL], !us.isEmpty { attach(us); return true }
        if pb.availableType(from: [.rtf, .rtfd]) == nil, let t = pb.availableType(from: [.png, .tiff]), let d = pb.data(forType: t) {
            attach(d, name: t == .png ? "Image.png" : "Image.tiff"); return true
        }
        guard let ps = pb.readObjects(forClasses: [NSFilePromiseReceiver.self]) as? [NSFilePromiseReceiver], !ps.isEmpty else { return false }
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-drop-" + UUID().uuidString)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let originHost = chatHost, originTab = activeTabID
        final class Left { var n = 0, held = 0, late = false }  // n: files still to come (the promise queue's); held: of `reading` (the main thread's)
        let left = Left(), q = OperationQueue()
        q.maxConcurrentOperationCount = 1
        left.n = ps.reduce(0) { $0 + max(1, $1.fileNames.count) }
        left.held = left.n; adjustReading(left.n, tab: originTab, origin: originHost)  // Send waits for them, but not forever: a promise may never be kept
        let release = { [weak self] (k: Int) in let k = min(k, left.held); left.held -= k; self?.adjustReading(-k, tab: originTab, origin: originHost) }
        DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in  // what hasn't come by then is dropped, and said: a turn waiting on it goes without it
            if left.held > 0 { left.late = true; self?.add((nil, "\(left.held == 1 ? "A dropped file" : "\(left.held) dropped files") didn't arrive in 30 seconds: drop \(left.held == 1 ? "it" : "them") again."), toTab: originTab, on: originHost) }
            release(left.held)
        }
        for r in ps {
            r.receivePromisedFiles(atDestination: dir, options: [:], operationQueue: q) { [weak self] url, err in
                let got = err == nil ? chatFile(at: url) : (nil, "A dropped file couldn't be received.")
                left.n -= 1
                if left.n <= 0 { try? FileManager.default.removeItem(at: dir) } else { try? FileManager.default.removeItem(at: url) }
                DispatchQueue.main.async { if !left.late { self?.add(got, toTab: originTab, on: originHost) }; release(1) }  // a late one would ride with something said after
            }
        }
        return true
    }
    /// ⌘V in the chat field with files or an image on the clipboard (and no text): attach them. True = taken.
    func pasteFiles() -> Bool {
        let pb = NSPasteboard.general
        if pb.availableType(from: [.fileURL]) == nil && pb.string(forType: .string) != nil { return false }  // text pastes as text
        return dropped(pb)
    }
    @Published var input = "" { didSet { if !recalling && !switchingTabs { hp = -1; saveDraft() }; matchSend() } }  // typing over a recalled prompt makes it the draft
    // Prompt history (forwarded to shared AppSettings)
    var sent: [Sent] { get { settings.sent } set { settings.sent = newValue } }
    @Published var hp = -1  // ↑ position in `sent`; -1 = the draft
    @Published var hq: String?  // the ⌃R query; nil = closed
    @Published var hsel = 0
    var hsaved = "", recalling = false, toEnd = false  // toEnd: the key monitor puts the caret at the end after this key

    // MARK: Model preferences (forwarded to shared AppSettings)

    typealias ModelPrefKey = AppSettings.ModelPrefKey
    var model: String { get { settings.model } set { settings.model = newValue } }
    var effort: String { get { settings.effort } set { settings.effort = newValue } }
    var modelFallbacks: [ModelFallback]? { get { settings.modelFallbacks } set { settings.modelFallbacks = newValue } }
    var designModel: String { get { settings.designModel } set { settings.designModel = newValue } }
    var designEffort: String { get { settings.designEffort } set { settings.designEffort = newValue } }
    var designFallbacks: [ModelFallback]? { get { settings.designFallbacks } set { settings.designFallbacks = newValue } }
    var termNameModel: String { get { settings.termNameModel } set { settings.termNameModel = newValue } }
    var termNameEffort: String { get { settings.termNameEffort } set { settings.termNameEffort = newValue } }
    var termNameFallbacks: [ModelFallback]? { get { settings.termNameFallbacks } set { settings.termNameFallbacks = newValue } }
    var modelFavorites: [ModelFavorite] { get { settings.modelFavorites } set { settings.modelFavorites = newValue } }
    var termAutoName: Bool { get { settings.termAutoName } set { settings.termAutoName = newValue } }
    var nextModel: String { get { settings.nextModel } set { settings.nextModel = newValue } }
    var nextEffort: String { get { settings.nextEffort } set { settings.nextEffort = newValue } }
    var nextFallbacks: [ModelFallback]? { get { settings.nextFallbacks } set { settings.nextFallbacks = newValue } }
    var designParallel: Int { get { settings.designParallel } set { settings.designParallel = newValue } }
    private func activeFallbacks(for slot: ModelPrefKey, saved: [ModelFallback]?, primary: String) -> [ModelFallback] {
        resolvedModelFallbacks(saved: saved, primaryModel: primary, rawOptions: availableModels, tier: slot.tier, allowedHarnesses: slot.allowedHarnesses)
    }
    /// Resolved per-provider fallback chains for each of the four Settings model selectors.
    var activeChatFallbacks: [ModelFallback] { activeFallbacks(for: .chat, saved: modelFallbacks, primary: model) }
    var activeDesignFallbacks: [ModelFallback] { activeFallbacks(for: .design, saved: designFallbacks, primary: designModel) }
    var activeNextFallbacks: [ModelFallback] { activeFallbacks(for: .next, saved: nextFallbacks, primary: nextModel) }
    var activeTermNameFallbacks: [ModelFallback] { activeFallbacks(for: .termName, saved: termNameFallbacks, primary: termNameModel) }
    enum DesktopHelper { case look, status, tabName }

    /// Window styling follows chat, status follows next-step suggestions. Only the three
    /// writer CLIs have a local invocation. Never reinterpret another provider as Claude.
    func helperChain(_ helper: DesktopHelper) -> [ModelFallback] {
        let primary: String, effort: String, backups: [ModelFallback]
        switch helper {
        case .look: (primary, effort, backups) = (model, self.effort, activeChatFallbacks)
        case .status: (primary, effort, backups) = (nextModel, nextEffort, activeNextFallbacks)
        case .tabName: (primary, effort, backups) = (termNameModel, termNameEffort, activeTermNameFallbacks)
        }
        let first = ModelFallback(harness: harnessOf(primary), model: primary, effort: effort)
        var seen = Set<String>()
        return ([first] + backups).compactMap { pick in
            let h = harnessOf(pick.model)
            let id = routeModel(pick.model).id ?? (h == "claude" ? "claude-haiku-5-5" : nil)
            guard writerHarnesses.contains(h), seen.insert("\(h):\(id ?? "")").inserted,
                  !isLocallyCapped(h, model: id) else { return nil }
            return ModelFallback(harness: h, model: pick.model, effort: pick.effort.isEmpty ? effort : pick.effort)
        }
    }

    // MARK: Telemetry (forwarded to shared TelemetryStore)

    var usageSnapshot: [[String: Any]]? { get { telemetry.usageSnapshot } set { telemetry.usageSnapshot = newValue } }
    var localLimitUntil: [String: Date] { get { telemetry.localLimitUntil } set { telemetry.localLimitUntil = newValue } }
    func updateUsageCaps(_ usage: [[String: Any]]?) { telemetry.updateUsageCaps(usage) }
    var hostMetrics: [String: HostMetricsSnapshot] { get { telemetry.hostMetrics } set { telemetry.hostMetrics = newValue } }
    func updateHostMetrics(_ raw: Any?, defaultHost: String = host) { telemetry.updateHostMetrics(raw, defaultHost: defaultHost) }
    func isLocallyCapped(_ harness: String, model: String? = nil, now: Date = Date()) -> Bool { telemetry.isLocallyCapped(harness, model: model, now: now) }
    func recordLocalLimit(_ harness: String, model: String? = nil, now: Date = Date()) { telemetry.recordLocalLimit(harness, model: model, now: now) }
    var modelSources: [String: String] { get { telemetry.modelSources } set { telemetry.modelSources = newValue } }
    var availableModels: [(String, String)] { get { telemetry.availableModels } set { telemetry.availableModels = newValue } }
    var modelDiscovery: ModelDiscovery { get { telemetry.modelDiscovery } set { telemetry.modelDiscovery = newValue } }
    func loadModels(force: Bool = false) { telemetry.loadModels(force: force, using: executor) }
    func refreshModelsOnAppear() { telemetry.refreshModelsOnAppear(using: executor) }
    var modelName: String { telemetry.modelName(for: model) }
    @Published var context = 0 { didSet { if !switchingTabs && activeTabID == ChatTabInfo.mainID && (session > 0 || sameHost(chatHost, host)) { ud.set(context, forKey: meterKeys.context) } } }  // init reads this chat's
    @Published var window = 0 { didSet { if !switchingTabs && activeTabID == ChatTabInfo.mainID && (session > 0 || sameHost(chatHost, host)) { ud.set(window, forKey: meterKeys.window) } } }  // 0: unknown, the meter shows tokens only
    @Published var tps = 0.0
    @Published var outTok = 0  // this run's output tokens, for the live line
    var liveLine: Bool { get { settings.liveLine } set { settings.liveLine = newValue } }
    var verbose: Bool { get { settings.verbose } set { settings.verbose = newValue } }
    let feed = Feed()
    var fedFrom: [String: Watched]?  // the last snapshot the feed saw; nil: the next one is the baseline
    func log(_ src: FeedLine.Src, _ who: String, _ kind: FeedLine.Kind, _ text: String) { if verbose { feed.add(src, who, kind, text) } }
    /// A dashboard button's command, and how it ended: its JSON's error, else the exit code. Into the feed, and (tell) queued
    /// for Chief's next turn, so it doesn't ask about a merge you just did or miss one that failed (#175).
    func acted(_ who: String, _ what: String, _ code: Int32, _ out: String, tell: Bool = true) {
        let o = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any]
        let why = o?["error"] as? String ?? (code == 0 ? nil : "exit \(code)")
        let waiting = why == nil && o?["waiting"] as? String == "trust" ? (o?["status"] as? String ?? "sent, waiting on a trust prompt") : nil
        log(.greenlight, who, why == nil ? .action : .failed, "\(what): " + (why ?? waiting ?? "done"))
        // risks: a Delete that only asked to confirm; paused: a new workspace's preflight asking first. Neither did anything yet.
        guard tell, o?["risks"] == nil, o?["paused"] == nil else { return }
        let mr = pucks.first { $0["name"] as? String == who || $0["path"] as? String == who }?["mr"] as? [String: Any]  // a failure names no MR
        keepDone(doneSince + [actedLine(who, what, why, o, mr)])
    }
    /// A worktree's board name (the path itself when the board doesn't have it).
    func wsName(path: String) -> String { pucks.first { $0["path"] as? String == path }?["name"] as? String ?? path }
    /// The workspace a button made (dash.py's answer: a new worktree's path), else nil.
    func made(_ out: String) -> String? {
        let o = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any]
        guard o?["ok"] as? Bool == true else { return nil }
        return (o?["path"] as? String).map { wsName(path: $0) }
    }
    /// Buttons pressed since Chief's last turn (acted), oldest first. The next turn takes them (start), and gives them back if it fails.
    var doneSince: [String] = []
    static let doneCap = 12, doneLineMaxBytes = 1024, doneMaxBytes = 8000  // chat.py done_note keeps the newest 8000 characters
    static let doneMore = "- (more buttons before these, not listed)"
    /// Collapses newlines and caps one `--done` line to `limit` UTF-8 bytes so an approval or button payload can't bloat ssh argv.
    static func boundDoneLine(_ line: String, limit: Int = doneLineMaxBytes) -> String {
        let flat = line.split(whereSeparator: \.isNewline).joined(separator: " ")
        guard flat.utf8.count > limit else { return flat }
        let ellipsis = "…"
        let budget = max(0, limit - ellipsis.utf8.count)
        var out = "", bytes = 0
        for ch in flat {
            let n = String(ch).utf8.count
            if bytes + n > budget { break }
            out.append(ch); bytes += n
        }
        return out + ellipsis
    }
    /// The line for a denied card. Its calls share the line's bytes evenly, so one long command never hides that another was denied too;
    /// past about 55 calls, where a share would be too short to read, it names the first ones and counts the rest.
    static func deniedLine(_ whats: [String]) -> String {
        let head = "Denied: ", sep = ", ", whole = head + whats.joined(separator: sep)
        guard whole.utf8.count > doneLineMaxBytes, !whats.isEmpty else { return boundDoneLine(whole) }
        let room = doneLineMaxBytes - head.utf8.count - 24, named = min(whats.count, room / 18)  // 24: ", and N more"
        let share = room / named - sep.utf8.count, rest = whats.count - named
        return boundDoneLine(head + whats.prefix(named).map { boundDoneLine($0, limit: share) }.joined(separator: sep)
                             + (rest > 0 ? ", and \(rest) more" : ""))
    }
    /// Caps `--done` by line count (`doneCap`) and total UTF-8 byte length (`doneMaxBytes`), keeping the newest lines.
    static func boundDone(_ all: [String]) -> [String] {
        let raw = all.map { $0 == doneMore ? doneMore : boundDoneLine($0) }
        let totalBytes = { (xs: [String]) in xs.reduce(0) { $0 + $1.utf8.count } + max(0, xs.count - 1) }
        if raw.count <= doneCap && totalBytes(raw) <= doneMaxBytes { return raw }
        var kept = raw.filter { $0 != doneMore }
        if kept.count > doneCap - 1 { kept = Array(kept.suffix(doneCap - 1)) }
        let maxKeptBytes = doneMaxBytes - doneMore.utf8.count - 1
        while kept.count > 1 && totalBytes(kept) > maxKeptBytes { kept.removeFirst() }
        return [doneMore] + kept
    }
    private func keepDone(_ all: [String]) {
        doneSince = Core.boundDone(all)
    }
    /// A snapshot's agent and lifecycle changes, into the feed.
    func fed(_ pucks: [[String: Any]]) {
        let (now, lines) = feedDiff(fedFrom, pucks)
        fedFrom = now
        for l in lines { log(l.0, l.1, l.2, l.3) }
        carryOn()
    }

    // Chief's [console: …] on an agent waiting on the user: once they answer it there (type in that workspace's terminal) and the
    // board sees it work again, Chief carries on by itself, once: no "I did that". Never typed for them; a newer message drops it.
    var pointed: Pointed?
    func point(_ w: String, on h: String) {
        pointed = consolePuck(w, pucks).flatMap { p in
            agentState(p) == "waiting" ? Pointed(path: wsPath(p["path"] as? String ?? ""), name: p["name"] as? String ?? w, host: h) : nil
        }
    }
    /// A newer message (submit, send, a spoken turn): drops the pointer, and a reply still running won't arm one when it ends.
    func newerMessage() { pointed = nil; run?.superseded = true }
    var keyAt = Date.distantPast  // the last key in any Basement pane (Run.carry)
    /// Keys typed in a Basement pane on this worktree (App's "in", typedKeys). Keys before the pointing reply ends don't count
    /// (nothing is armed yet): they answer once it opens the console.
    /// ponytail: any tab on that worktree counts, a shell beside the agent too; match the pane's session if that misfires
    func typed(in cwd: String) { keyAt = Date(); if pointed?.path == wsPath(cwd), pointed?.moved == nil { pointed?.typed = keyAt } }
    /// Each board snapshot (fed) and each turn's end (next): held while a turn runs, something waits to be sent, or voice mode
    /// has the floor (Voice.holdsFloor); the next snapshot tries again.
    func carryOn() {
        guard let pt = pointed else { return }
        guard let p = pointedStep(pt, pucks) else { pointed = nil; return }
        pointed = p
        guard let st = p.moved, run == nil, clearing == 0, queue.isEmpty, !hasPendingApproval, !voice.holdsFloor else { return }
        pointed = nil
        msgs.append(Msg(.note, "\(p.name)'s agent is \(st == "done" ? "done" : "working") again: carrying on."))
        let body = "(Greenlight, not typed by the user: after your [console: …] they typed in \(p.name)'s terminal, and its agent is now "
            + "\(st), no longer waiting on them.) Read its screen and confirm in a line that it moved on (if it's asking again, say what"
            + (st == "done" ? "; if it was interrupted and asks what to do instead, or has an unsent draft, they're still on it: say so" : "") + "). "
            + "Then carry on to the next workspace blocked on the user, as you were, opening its terminal; if none is left, say so and "
            + "take them back up with [console: \(centerMark)]."
        let onChat = sameHost(p.host, chatHost), r = Run("Carry on: \(p.name) resumed", on: p.host)  // the Chief that pointed: it has the walk-through
        if !onChat { r.meterStale = true }
        r.carry = p
        start(r, chatSend(on: p.host, scoped: onChat), tellDone: onChat, stdin: onChat && voice.on ? voiceNote + body : body)
    }
    @Published var lastTps = 0.0
    @Published var connected = false
    var serverConnected = false
    func syncConnected() { connected = isLocalHost(chatHost) || serverConnected }
    @Published var unread = 0
    /// Isolated 1 Hz clock observed only by `RunCard` and `Activity` so ticking elapsed time never invalidates `ChatView`.
    final class RunClock: ObservableObject { @Published var now = Date() }
    let runClock = RunClock()
    var now: Date { get { runClock.now } set { runClock.now = newValue } }
    var name: String { get { settings.name } set { settings.name = newValue } }
    @Published var editingName = false
    @Published var hint = ""  // hover text for the footer buttons; native tooltips are slow
    @Published var voiceTest = ""  // Settings' Test of the speaking voice: what happened
    @Published var keying = false  // the next chord becomes the voice shortcut: Settings shows the recorder in place
    static let keyPrompt = "Press the new voice shortcut, with ⌃, ⌥ or ⌘ (Esc cancels)"
    /// The menu's voice-shortcut prompt is up (Settings' Change… shows its own recorder): hover hints leave it alone until a key comes.
    var prompting: Bool { keying && hint == Core.keyPrompt }
    @Published var questions: [Question] = [] {  // init reads questionsURL
        didSet {
            questionsRev &+= 1
            questionCache = nil
            saveQuestions()
            if !reopenFailures.isEmpty {  // a question that is open again, or gone, has nothing left to explain
                let resolved = Set(questions.filter { $0.answer?.hasPrefix("(resolved:") == true }.map(\.id))
                let kept = reopenFailures.filter { resolved.contains($0.key) }
                if kept.count != reopenFailures.count { reopenFailures = kept }
            }
        }
    }
    @Published var inboxOpen = false {
        didSet {
            if !inboxOpen {
                inboxConfirm = false; inboxShowAll = false; inboxShowAutoCleared = false
                if oldValue { reopenFailures = [:] }  // not on every `= false`: one that failed after the close hasn't been seen
            } else if !oldValue, let q = inboxFocus { recordPingOpen(q, via: "inbox") }
        }
    }
    @Published var inboxShowAll = false  // when true, the main Inbox temporarily reveals waiting questions from other projects (#664)
    @Published var inboxShowAutoCleared = false  // when true, expands the recently auto-cleared list with Reopen actions
    @Published var inboxPick: UUID? {  // the inbox's open row (inboxFocus), ↑↓ to move
        didSet {
            if inboxOpen, let q = inboxFocus { recordPingOpen(q, via: "inbox") }
        }
    }
    @Published var inboxConfirm = false  // Clear all's "Dismiss all N?" in the footer
    @Published var replyingTo: UUID?
    @Published var replyText = ""
    var engine: String { get { settings.engine } set { settings.engine = newValue } }
    var voiceMods: Int { get { settings.voiceMods } set { settings.voiceMods = newValue } }
    var voiceCode: Int { get { settings.voiceCode } set { settings.voiceCode = newValue } }
    var voiceKey: String { get { settings.voiceKey } set { settings.voiceKey = newValue } }
    @Published var recording: Date?
    @Published var transcribing = false
    @Published var levels = [Float](repeating: 0, count: 28)  // recent mic levels 0...1, newest last
    var settingsOpen: Bool { get { settings.settingsOpen } set { settings.settingsOpen = newValue } }
    var settingsTab: String { get { settings.settingsTab } set { settings.settingsTab = newValue } }
    var settingsRepo: String { get { settings.settingsRepo } set { settings.settingsRepo = newValue } }
    var quiet: Bool { get { settings.quiet } set { settings.quiet = newValue } }
    // MARK: away hours (#643, app-only)
    /// --uitest/--unittest pin midday so banner tests never land in the real away window; tests move it to the hour they need.
    static let defaultAwayClock: () -> Date = (uitest || unittest)
        ? { Calendar.current.date(bySettingHour: 12, minute: 0, second: 0, of: Date()) ?? Date() } : { Date() }
    var awayClock: () -> Date = Core.defaultAwayClock
    var awayCalendar: Calendar = .autoupdatingCurrent  // follows a time zone change, as "local time on this Mac" says
    var awayHoursEnabled: Bool { get { settings.awayHoursEnabled } set { settings.awayHoursEnabled = newValue } }
    var awayStartMinutes: Int { get { settings.awayStartMinutes } set { settings.awayStartMinutes = newValue } }
    var awayEndMinutes: Int { get { settings.awayEndMinutes } set { settings.awayEndMinutes = newValue } }
    var awayInterruptKinds: [String] { get { settings.awayInterruptKinds } set { settings.awayInterruptKinds = newValue } }
    var awayHoursConfig: AwayHours { settings.awayHoursConfig }
    private var heldBanners: [HeldBanner] = []
    /// An answer on its way (#643): the question's held banner, if away hours held it, and how a resolve or a newer ping closed it
    /// meanwhile. A delivery that fails (answerBack) reopens it, held with that banner, or leaves it closed; one that lands settles it.
    private var answersSending: [UUID: (banner: HeldBanner?, closed: String?, at: Int)] = [:], answerSeq = 0  // at: answerSeq, not a clock
    /// The answers on their way: a page that opens meanwhile hears of them, since a question leaves the inbox at the click.
    var answersOut: [(q: Question, text: String)] {
        questions.compactMap { q in q.answer.flatMap { t in answersSending[q.id].flatMap { $0.closed == nil && !answersRecorded.contains(q.id) ? (q, t) : nil } } }
    }
    /// mc.answerState's word that this question's answer is on its way; nil when none is.
    func sendingWord(_ id: String) -> [String: Any]? { answersOut.first { $0.q.id.uuidString == id }.map { answerPayload($0.q, $0.text, "sending", nil) } }
    private var answersRecorded = Set<UUID>()  // their host has them ("sent"): only Chief's turn about them is still to come
    /// mc.answerState's argument.
    func answerPayload(_ q: Question, _ text: String, _ state: String, _ why: String?) -> [String: Any] {
        ["id": q.id.uuidString, "ts": q.ts.timeIntervalSince1970, "ws": q.targetWorkspaces, "q": q.text, "text": text, "options": q.options, "state": state,
         "why": why as Any? ?? NSNull()].merging(hostFields(q)) { $1 }
    }
    func settleAnswer(_ id: UUID) { answersRecorded.remove(id); answersSending.removeValue(forKey: id); unmarkSending(id) }
    /// Its saved Question.sending goes too: this run heard how the answer ended, so a relaunch has nothing to reconcile.
    private func unmarkSending(_ id: UUID) {
        launchPending.remove(id)
        for i in questions.indices where questions[i].id == id && questions[i].sending != nil { questions[i].sending = nil }
    }
    /// A resolve or a newer ask closed a decision whose answer an earlier run left sending: it stays answered, whatever a lookup said.
    private func unmarkEarlierSends(where match: (Question) -> Bool) {
        for i in questions.indices where questions[i].sending != nil && answersSending[questions[i].id] == nil && match(questions[i]) {
            questions[i].sending = nil
        }
    }
    /// The answers this launch found still sending (an earlier run quit first): the only ones it reconciles. Its own sends settle
    /// through deliver(), even one the in-flight cap stopped tracking.
    private var launchPending = Set<UUID>()  // set in init, from questions.json
    private var reconciling = Set<UUID>(), reconcileBackoff: [String: TimeInterval] = [:], reconcileRetrying = Set<String>()  // by hostNorm
    /// No answer an earlier run left sending still waits for its host's first word (Desk rounds count what that word restores).
    /// A host whose lookup failed counts as settled: its retries go on, but a dead link never holds a round back.
    var sendsReconciled: Bool {
        !questions.contains { launchPending.contains($0.id) && $0.ping && $0.answer != nil && $0.sending != nil
            && reconcileBackoff[hostNorm(askedOn($0))] == nil }
    }
    /// Runs a reconcile retry later (tests: capture it and run it themselves).
    var scheduleReconcile: (TimeInterval, @escaping () -> Void) -> Void = { secs, run in DispatchQueue.main.asyncAfter(deadline: .now() + secs, execute: run) }
    /// How long after an answer started sending a relaunch waits before asking about it: a quit's own decisions.answer may still be writing.
    static var reconcileAfter: TimeInterval = 30
    /// Ping answers an earlier run left sending (it quit before decisions.answer returned): once `h`'s outbox starts, ask `h` which
    /// decisions are still open. Each one still open there comes back to the queue, with its away hold; a delivered or closed one stays
    /// answered. A failed lookup tries again with backoff (and at the next #start). This run's own answers on their way are not touched.
    func reconcileSending(on h: String, now: Date = Date()) {
        let marked = questions.filter { launchPending.contains($0.id) && $0.ping && $0.answer != nil && $0.sending != nil
            && answersSending[$0.id] == nil && !reconciling.contains($0.id) && sameHost(askedOn($0), h) }
        let ids = marked.filter { now.timeIntervalSince($0.sending?.since ?? now) >= Self.reconcileAfter }.map(\.id)
        if ids.count < marked.count, let soonest = marked.compactMap({ $0.sending?.since }).max() {  // too fresh: ask once they're settled
            retryReconcile(on: h, after: Self.reconcileAfter - now.timeIntervalSince(soonest) + 1)
        }
        guard !ids.isEmpty else { return }
        reconciling.formUnion(ids)
        _ = executor.run("\(pyCmd(on: h))/decisions.py list --open --json", on: h) { [weak self] result in
            guard let self else { return }
            self.reconciling.subtract(ids)
            guard result.succeeded, let recs = result.jsonArray() else {
                let wait = min(600, (self.reconcileBackoff[hostNorm(h)] ?? 30) * 2)
                self.reconcileBackoff[hostNorm(h)] = wait
                return self.retryReconcile(on: h, after: wait)
            }
            self.reconcileBackoff[hostNorm(h)] = nil
            self.reopenUnsent(Set(ids), open: recs, on: h)
        }
    }
    private func retryReconcile(on h: String, after secs: TimeInterval) {  // one waiting retry per host, however many #starts fail
        guard reconcileRetrying.insert(hostNorm(h)).inserted else { return }
        scheduleReconcile(max(1, secs)) { [weak self] in
            self?.reconcileRetrying.remove(hostNorm(h))
            self?.reconcileSending(on: h)
        }
    }
    /// `open`: decisions.py's open records on `h`. A marked answer whose decision is among them never landed: it waits again, held as
    /// before, and its reply is kept in chat (a typed one has no other copy). Matched by record id; one saved without it by key and wording.
    func reopenUnsent(_ ids: Set<UUID>, open recs: [[String: Any]], on h: String) {
        var qs = questions, back: [(Question, String)] = []
        for i in qs.indices where ids.contains(qs[i].id) && qs[i].sending != nil && answersSending[qs[i].id] == nil {
            let q = qs[i], heldAt = q.sending?.heldAt
            qs[i].sending = nil; launchPending.remove(q.id)  // settled: answered again, it is this run's own send
            let isOpen = recs.contains { r in
                if let id = q.record { return r["id"] as? String == id }
                return r["via"] as? String == "ping" && r["question"] as? String == q.text && r["key"] as? String == q.key
            }
            guard let text = q.answer, isOpen,
                  !qs.contains(where: { $0.id != q.id && $0.ping && $0.answer == nil && $0.key == q.key && (q.key != nil || $0.text == q.text)
                      && sameHost(askedOn($0), h) }) else { continue }  // asked again since: that one is the open question
            qs[i].answer = nil
            if qs[i].awayHeldAt == nil { qs[i].awayHeldAt = heldAt }
            back.append((qs[i], text))
        }
        questions = qs  // one write, not one per question
        for (q, text) in back {
            let why = "Greenlight quit before your answer reached \(hostDisplayName(h))"
            let whereNow = q.inQueue ? "in the Decision Queue" : "on its workspace card"
            msgs.append(Msg(.note, "\(why). The question is back \(whereNow).\nQuestion: \(q.text)\nYour answer: \(text)"))
            onAnswer(q, text, "failed", why)
            if let r = q.interrupt?.reason, q.awayHeldAt == nil, q.bannerReason != r.banner { notify(for: q) }  // it came while the answer was on its way
        }
    }
    /// Its host has it, and Chief's turn about it is still to come.
    func answerRecorded(_ q: Question, _ text: String) { answersRecorded.insert(q.id); onAnswer(q, text, "sent", nil) }
    /// Delivered (decisions.py's tick, or the turn that carried it finished): it stays answered, and a failure can't reopen it any more.
    func answerLanded(_ q: Question, _ text: String, _ state: String) { settleAnswer(q.id); onAnswer(q, text, state, nil) }
    private func closeSending(where match: (Question) -> Bool, as closed: String) {  // the first close stands: a later resolve of its successor doesn't rename it
        for (id, a) in answersSending where a.closed == nil && questions.contains(where: { $0.id == id && $0.answer != nil && match($0) }) {
            answersSending[id] = (a.banner, closed, a.at)
        }
    }
    /// Held pings wait for their host's outbox to catch up, so a resolve sent while the Mac was off or asleep lands first: by
    /// hostNorm, `outboxGrace` after its tail's #start or the last wake, whichever is later, or, while it's down or never
    /// started (a host no longer configured), `outboxGiveUp` after it went down or launch.
    private var outboxStarted = [String: Date]()  // its tail's #start, while it runs
    private var outboxDown = [String: Date]()  // since it last went down, kept through failed retries; ignored while it runs
    private var outboxWokeAt: Date?
    private var outboxSince = Core.outboxNow()  // launch; a wake moves it so the give-up comes at least one grace after the wake
    static let defaultOutboxGrace: TimeInterval = 30
    static var outboxGrace = defaultOutboxGrace, outboxGiveUp: TimeInterval = 300
    static var outboxNow: () -> Date = { Date() }  // tests move it
    /// A wake: a tail that didn't notice the sleep yet waits its grace again, and a host that's down (or never started) gets at
    /// least that long too, to reconnect and bring the sleep's resolves, but no more: frequent wakes never hold its pings for good.
    func outboxWoke() {
        let now = Self.outboxNow(), cutoff = now.addingTimeInterval(Self.outboxGrace - Self.outboxGiveUp)
        outboxWokeAt = now
        for (k, t) in outboxDown { outboxDown[k] = max(t, cutoff) }
        outboxSince = max(outboxSince, cutoff)
    }
    /// A tail exited. It counts as down from now only if it had been up past its grace since its #start (not since a wake); a
    /// start that died at once (a retry that can't run, an unreachable host) keeps the earlier time, so the give-up still comes.
    func outboxExited(_ h: String) {
        let k = hostNorm(h), now = Self.outboxNow()
        let wasUp = outboxStarted[k].map { now.timeIntervalSince($0) >= Self.outboxGrace } ?? false
        outboxStarted[k] = nil
        if wasUp || outboxDown[k] == nil { outboxDown[k] = now }
    }
    func outboxCaughtUp(_ h: String) -> Bool {
        let k = hostNorm(h), now = Self.outboxNow()
        if let r = outboxStarted[k] { return now.timeIntervalSince(max(r, outboxWokeAt ?? r)) >= Self.outboxGrace }
        return now.timeIntervalSince(outboxDown[k] ?? outboxSince) >= Self.outboxGiveUp
    }
    // MARK: Window, host, vim & appearance settings (forwarded to shared AppSettings)

    var bugReports: String { get { settings.bugReports } set { settings.bugReports = newValue } }
    var menuClick: String { get { settings.menuClick } set { settings.menuClick = newValue } }
    var editor: String { get { settings.editor } set { settings.editor = newValue } }
    var termOpens: String { get { settings.termOpens } set { settings.termOpens = newValue } }
    var rideTime: Double { get { settings.rideTime } set { settings.rideTime = newValue } }
    var localName: String { get { settings.localName } set { settings.localName = newValue } }
    var localShown: String { settings.localShown }
    var testHostEnabled: Bool { get { settings.testHostEnabled } set { settings.testHostEnabled = newValue } }
    var runHost: String { get { settings.runHost } set { settings.runHost = newValue } }
    var runHome: String { get { settings.runHome } set { settings.runHome = newValue } }
    var runCode: String { get { settings.runCode } set { settings.runCode = newValue } }
    var hostCheck: String { get { settings.hostCheck } set { settings.hostCheck = newValue } }
    var hostPending: Bool { settings.hostPending }
    func testHost() { settings.testHost(executor: executor) }
    func relaunch() { settings.relaunch() }
    var sidebarSlide: Double { get { settings.sidebarSlide } set { settings.sidebarSlide = newValue } }
    var dockIcon: String { get { settings.dockIcon } set { settings.dockIcon = newValue } }
    func showDockIcon() { settings.showDockIcon() }
    var vim: Bool { get { settings.vim } set { settings.vim = newValue } }
    var vimStart: String { get { settings.vimStart } set { settings.vimStart = newValue } }
    @Published var vimMode = "insert"  // init sets from settings.vimStart
    lazy var vimKeys: Vim = {
        let v = Vim()
        v.mode = vimMode
        v.onMode = { [weak self] in self?.vimMode = $0 }
        return v
    }()
    var look: Int { get { settings.look } set { settings.look = newValue } }
    func restyle(_ change: () -> Void) { settings.restyle(change) }
    var recorder: Dictation?
    var shortcut: String { settings.shortcut }
    var popoverShown: () -> Bool = { false }  // the chat visible and in front
    /// In its own window, not the right pane: each Center window's chat on its own (a second window's from that window's knob).
    @Published var chatOut = false { didSet { ud.set(chatOut, forKey: Core.chatOutKey(session)) } }
    static func chatOutKey(_ session: Int) -> String { session == 0 ? "chatOut" : "chatOut-\(session)" }
    var popChat: (Bool) -> Void = { _ in }  // true: its own window; false: back in the right pane
    var openPage: (String) -> Void = { _ in }  // show a workspace's page in the dashboard (the inbox's Open workspace)
    var openBasement: (String) -> Void = { _ in }  // a worktree's path: the Basement on it (the dashboard's Basement button)
    var dockWorkspace: (String) -> Void = { _ in }  // a workspace's name: into this window's context dock, as a ⌘⌥-click on its hex
    /// A workspace link on the stage or the canvas (#14), by the name the app's own list has at the index you clicked: its page
    /// in Center, the Basement on it, or into Chief's context. A name the snapshot no longer has does nothing.
    func stageAct(_ a: StageWsAction, _ name: String?) {
        guard let name, let p = pucks.first(where: { $0["name"] as? String == name }) else { return }
        switch a {
        case .open: openPage(name)
        case .basement:
            guard let path = p["path"] as? String, isValidPosixPath(path) else { return }
            openBasement(path)
        case .attach: dockWorkspace(name)
        }
        Diag.event("action", ["cmd": "stage_" + String(a.rawValue.dropFirst("greenlight-".count))])  // which link, never which workspace
    }
    @Published var missed = 0  // replies and pings that landed while the chat was hidden: the dashboard toggle's badge
    @Published var greenlightEveryLoading = false  // the schedule is being read; greenlightEveryNote says why the last read or save failed
    @Published var ctxOpen = false  // the chat footer's Context popover
    @Published var hostMetricsOpen = false  // the chat header's host resource metrics popover
    var reloadFluid: () -> Void = {}
    var onHostBack: () -> Void = {}  // App: the host answered a new connection, so terminals that gave up on it reconnect
    var onAnswer: (_ q: Question, _ text: String, _ state: String, _ why: String?) -> Void = { _, _, _, _ in }  // App: the dashboard's mc.answerState
    var onQuestionsChanged: () -> Void = {}  // App: sync bell, decisions, Glance, and menubar immediately on any question retirement
    var onResolveRecord: (_ rid: String, _ host: String, _ answer: String?, _ reason: String, _ dismissed: Bool, _ superseded: Bool, _ ts: Date) -> Void = { _, _, _, _, _, _, _ in }  // App: forward host outbox retirement to L1 windows too
    var customPage: Bool { get { settings.customPage } set { settings.customPage = newValue } }
    var fluidURL: String { get { settings.fluidURL } set { settings.fluidURL = newValue } }
    var proc: Process?
    enum EveryFail: Equatable { case read, save }
    // The greenlight automation's interval in minutes (0 = off, -1 = a schedule that isn't "every N minutes"). It lives in greenlightHome/automations.json; this is the last value read.
    @Published var greenlightEvery = ud.object(forKey: "greenlightEvery") as? Int ?? 0
    @Published var greenlightEveryFail: EveryFail?
    @Published var greenlightTimerFailed = false  // schedule saved, but auto.py install failed (Retry retries install, not edit/show)
    var greenlightEveryNote: String {
        switch greenlightEveryFail {
        case .read: return "Couldn't read the schedule from \(host)."
        case .save: return "Couldn't save the schedule on \(host)."
        case nil: return greenlightTimerFailed ? "Saved the schedule, but couldn't start the timer on \(host)." : ""
        }
    }
    private var everyGen = 0
    private var everySaving = false
    private var everyPending: Int?

    /// "* * * * *" → 1, "*/15 * * * *" → 15, "0 * * * *" → 60; any non-uniform or other schedule → nil
    static func everyMinutes(_ cron: String) -> Int? {
        let fields = cron.split(whereSeparator: \.isWhitespace)
        guard fields.count == 5, fields[1...].allSatisfy({ $0 == "*" }) else { return nil }
        let m = fields[0]
        if m == "*" { return 1 }
        if m == "0" { return 60 }
        guard m.hasPrefix("*/") else { return nil }
        let s = m.dropFirst(2)
        guard s.allSatisfy(\.isNumber), let n = Int(s), n > 0, 60 % n == 0 else { return nil }
        return n
    }
    /// auto.py on a host where the scan was never scheduled: a fresh setup, not a failure
    private static func noAutomation(_ r: RPCResult) -> Bool { !r.succeeded && r.stderrTail.contains("no such automation") }

    func loadGreenlightEvery() {
        guard !everySaving else { return }
        greenlightEveryLoading = true
        let gen = everyGen
        executor.run("\(py)/auto.py show greenlight") { [weak self] result in
            let a = result.jsonObject()
            let m = (a?["schedule"] as? String).flatMap(Self.everyMinutes)
            DispatchQueue.main.async {
                guard let self else { return }
                self.greenlightEveryLoading = false
                guard gen == self.everyGen else { return }
                if Self.noAutomation(result) {
                    self.greenlightEvery = 0
                } else if result.succeeded, let a {
                    self.greenlightEvery = (a["enabled"] as? Bool ?? true) ? m ?? -1 : 0
                } else {
                    self.greenlightEveryFail = .read; return
                }
                ud.set(self.greenlightEvery, forKey: "greenlightEvery")
                self.greenlightEveryFail = nil
                if self.greenlightEvery == 0 { self.greenlightTimerFailed = false }
            }
        }
    }

    /// The user turned Greenlight's notifications off, or set them to show no banner. Not asked yet isn't off.
    static func bannersBlocked(_ status: UNAuthorizationStatus, _ style: UNAlertStyle) -> Bool {
        status == .denied || (status == .authorized && style == .none)
    }
    @Published var bannersOff = false  // macOS shows none of our banners: Settings › Autonomy says so
    var readNotificationSettings: (@escaping @Sendable (UNAuthorizationStatus, UNAlertStyle) -> Void) -> Void = { done in
        guard !uitest && !unittest && !selftest else { return }
        UNUserNotificationCenter.current().getNotificationSettings { s in done(s.authorizationStatus, s.alertStyle) }
    }
    func readBannersOff() {
        nonisolated(unsafe) let show = { [weak self] (off: Bool) in self?.bannersOff = off }  // only called on the main thread
        readNotificationSettings { status, style in
            let off = Self.bannersBlocked(status, style)
            DispatchQueue.main.async { show(off) }
        }
    }

    // Settings › Autonomy: autonomy.py on the host owns it (autonomy.json); this is the last report read
    @Published var autonomy: AutonomyReport?
    @Published var autonomyNote = ""
    @Published var barHelpOpen = false  // Settings › Autonomy › Full send answers: the (?) popover
    @Published var barDraftRepo = ""    // ...its add row's scope: "" all repos / all questions
    @Published var barDraftKind = ""
    private var autonomyReads = 0
    func loadAutonomy() {
        autonomyReads &+= 1
        let read = autonomyReads
        executor.run("\(py)/autonomy.py settings --json") { [weak self] result in
            guard let self, read == self.autonomyReads else { return }  // a newer read is out: this reply may predate the last save
            if result.succeeded, let r = result.decode(AutonomyReport.self) {
                self.autonomy = r; self.autonomyNote = ""
                let key = self.roundTimesSyncKey()
                if !unittest && !uitest && self.syncedRoundKey != key && !(r.deadline ?? []).isEmpty && self.needsRoundTimesSync(r) {
                    self.syncedRoundKey = key
                    self.setAutonomy(self.roundTimesSyncArgs())
                }
            } else {
                self.syncedRoundKey = ""
                self.autonomyNote = "Couldn't read autonomy settings from \(host)."
            }
        }
    }
    private var syncedRoundKey = ""
    private func roundTimesSyncKey(_ times: [String]? = nil, tz: String = TimeZone.current.identifier) -> String {
        "\(hostNorm(host))|\(Self.parseRoundTimes(times ?? roundTimes).map(\.label).joined(separator: ","))|\(tz)"
    }
    func roundTimesSyncArgs(_ times: [String]? = nil, tz: String = TimeZone.current.identifier) -> [String] {
        let t = Self.parseRoundTimes(times ?? roundTimes).map(\.label)
        return ["--round-times", t.isEmpty ? "off" : t.joined(separator: ","), "--tz", tz]
    }
    func needsRoundTimesSync(_ r: AutonomyReport, tz: String = TimeZone.current.identifier) -> Bool {
        guard let hostTimes = r.roundTimes else { return true }
        return Self.parseRoundTimes(hostTimes).map(\.label) != Self.parseRoundTimes(roundTimes).map(\.label) || (r.roundTz ?? "") != tz
    }
    /// autonomy.py set's arguments (`["--auto", "milestone", "on"]`, `["--gate", "0.35"]`), then the report again.
    func setAutonomy(_ args: [String]) {
        executor.run("\(py)/autonomy.py set \(args.map(shellQuote).joined(separator: " "))") { [weak self] result in
            if !result.succeeded { self?.autonomyNote = "Couldn't save that on \(host)." }
            self?.loadAutonomy()
        }
    }
    func undoAudit(_ id: String, on h: String = host) {  // on the host whose autonomy.py answered it
        executor.run("\(pyCmd(on: h))/autonomy.py undo \(shellQuote(id))", on: h) { [weak self] result in
            guard let self else { return }
            if !result.succeeded { self.autonomyNote = "Couldn't ask again on \(hostDisplayName(h))." }
            else {
                for i in self.questions.indices where self.questions[i].auto == id {
                    self.questions[i].auto = nil
                    let prev = (self.questions[i].answer ?? "").replacingOccurrences(of: "Auto: ", with: "").replacingOccurrences(of: "Deadline: ", with: "")
                    self.questions[i].answer = "Reconsidering: " + prev
                }
            }
            self.loadAutonomy()
        }
    }

    func setGreenlightEvery(_ m: Int) {
        guard m >= 0 else { return }  // -1 is "Custom", read-only
        everyGen &+= 1
        greenlightEvery = m
        if everySaving { everyPending = m; return }
        everySaving = true
        saveGreenlightEvery(m)
    }

    func retryGreenlightEvery() {
        if greenlightEveryFail == nil && greenlightTimerFailed {
            guard !everySaving else { return }
            everyGen &+= 1
            everySaving = true
            installGreenlightTimer()
        } else {
            loadGreenlightEvery()
        }
    }

    private func finishEveryOp(saved: Int? = nil, fail: EveryFail? = nil, timerFailed: Bool? = nil) {
        DispatchQueue.main.async {
            if let m = saved { ud.set(m, forKey: "greenlightEvery") }
            if let tf = timerFailed { self.greenlightTimerFailed = tf }
            if let next = self.everyPending {
                self.everyPending = nil
                self.saveGreenlightEvery(next)
                return
            }
            self.everySaving = false
            self.greenlightEveryFail = fail
            if fail == .save { self.greenlightEvery = ud.object(forKey: "greenlightEvery") as? Int ?? 0 }
        }
    }

    private func installGreenlightTimer(saved: Int? = nil) {
        guard !uitest else { finishEveryOp(saved: saved, fail: nil, timerFailed: false); return }  // uitest runs in a sandboxed GREENLIGHT_HOME; never touch the Mac's real LaunchAgent
        executor.run("\(py)/auto.py install --if-missing") { [weak self] installed in
            self?.finishEveryOp(saved: saved, fail: nil, timerFailed: !installed.succeeded)
        }
    }

    private func saveGreenlightEvery(_ m: Int) {
        executor.run("\(py)/auto.py edit greenlight " + (m == 0 ? "--disabled" : "--enabled --schedule '*/\(m) * * * *'")) { [weak self] result in
            guard let self else { return }
            guard Self.noAutomation(result) else {
                guard result.succeeded else { self.finishEveryOp(fail: .save); return }
                if m > 0 { self.installGreenlightTimer(saved: m) } else { self.finishEveryOp(saved: m, fail: nil, timerFailed: false) }
                return
            }
            if m == 0 { self.finishEveryOp(saved: 0, fail: nil, timerFailed: false); return }
            self.executor.run("\(py)/auto.py add greenlight --orchestrator --schedule '*/\(m) * * * *'") { [weak self] added in
                guard let self else { return }
                guard added.succeeded else { self.finishEveryOp(fail: .save); return }
                self.installGreenlightTimer(saved: m)
            }
        }
    }

    // System One (decide.py where greenlight runs): the model for its quick decisions. config.json's system_one is the truth; this is the last read.
    @Published var s1Provider = "local"
    @Published var s1Fallback = ""
    @Published var s1Key = false
    @Published var s1Loading = false
    @Published var s1Note = ""  // why the last read or save failed
    @Published var s1Test = ""  // the last Test's result
    private var s1Saves = SystemOneSaveQueue()
    private var s1Pending = 0
    private var s1Version = 0
    private var s1WriteError = false

    func loadSystemOne() {
        guard !s1Saves.busy && s1Saves.empty else { return }  // the final queued save reads the result
        systemOne("config", readConfig: true)
    }
    func setSystemOne(provider: String? = nil, fallback: String? = nil) {
        var saveFallback = fallback
        if let provider {
            let adjusted = fallbackAfterPrimaryChange(from: s1Provider, to: provider, fallback: s1Fallback)
            if fallback == nil && adjusted != s1Fallback { s1Fallback = adjusted; saveFallback = adjusted }
            s1Provider = provider
        }
        if let fallback { s1Fallback = fallback }
        s1Version += 1
        let cmd = "config" + (provider.map { " --provider \(shellQuote($0))" } ?? "") + (saveFallback.map { " --fallback \($0.isEmpty ? "none" : shellQuote($0))" } ?? "")
        if let first = s1Saves.enqueue(cmd) { saveSystemOne(first) }
    }
    private func saveSystemOne(_ cmd: String) {
        systemOne(cmd, finished: { [weak self] in
            guard let self else { return }
            if let next = self.s1Saves.finished() { self.saveSystemOne(next) }
            else { self.loadSystemOne() }
        })
    }
    // Full send (fullsend.py on the host): the model that runs a full-send workspace's agents and makes Chief's calls for it.
    @Published var fsModel = "claude-opus-5-5"
    @Published var fsEffort = "high"
    @Published var fsNote = ""  // why the last read or save failed
    private var fsSaves = SystemOneSaveQueue()
    private var fsVersion = 0
    /// Reads (no args) or saves the full-send model: `dash.py fullsend config --model M --effort E` on greenlight's host, one save
    /// at a time (each carries both, so none can undo another), then one read; a read never lands over a newer pick. A save also
    /// goes to this Mac when greenlight's host is another, so a workspace placed on the Mac runs the same model.
    func fullSendConfig(model: String? = nil, effort: String? = nil) {
        guard model != nil || effort != nil else {
            guard !fsSaves.busy && fsSaves.empty else { return }  // the queue's own final read is coming
            return fullSendRun("", version: fsVersion)
        }
        if let model { fsModel = model }
        if let effort { fsEffort = effort }
        fsVersion += 1
        let args = " --model \(shellQuote(fsModel)) --effort \(shellQuote(fsEffort))"
        if host != "local" { executor.run(DashCommand.fullsendConfig(model: fsModel, effort: fsEffort), on: "local") }
        if let first = fsSaves.enqueue(args) { fullSendSave(first) }
    }
    private func fullSendSave(_ args: String) {
        fullSendRun(args, version: -1) { [weak self] in
            guard let self else { return }
            if let next = self.fsSaves.finished() { self.fullSendSave(next) } else { self.fullSendConfig() }
        }
    }
    private func fullSendRun(_ args: String, version: Int, finished: (() -> Void)? = nil) {
        let cmd = DashCommand.fullsendConfig().command(on: host) + args
        executor.run(cmd) { [weak self] result in
            guard let self else { return }
            defer { finished?() }
            guard let a = result.jsonObject() else {
                self.fsNote = "Couldn't reach dash.py on \(host)."; return
            }
            if (a["ok"] as? Bool) == false { self.fsNote = a["error"] as? String ?? "Couldn't save the full-send model."; return }
            if args.isEmpty { self.fsNote = "" }
            guard version == self.fsVersion else { return }  // a save: the read after the queue shows what stuck; a stale read: dropped
            if let m = a["model"] as? String { self.fsModel = m }
            if let e = a["effort"] as? String { self.fsEffort = e }
        }
    }
    /// The TypeSafe key goes to decide.py on greenlight's host (its secrets file, 0600) over stdin: never on a command line.
    func setSystemOneKey(_ v: String) { systemOne(v.isEmpty ? "key --clear" : "key", stdin: v) }
    func systemOne(_ cmd: String, stdin: String = "", readConfig: Bool = false, finished: (() -> Void)? = nil) {
        let version = s1Version
        s1Pending += 1
        s1Loading = true
        executor.run("\(py)/decide.py \(cmd)", stdin: stdin) { [weak self] result in
            guard let self else { return }
            self.s1Pending -= 1
            self.s1Loading = self.s1Pending > 0
            defer { finished?() }
            guard result.succeeded, let a = result.jsonObject() else {
                if cmd.hasPrefix("config --") { self.s1WriteError = true }
                self.s1Note = "Couldn't reach decide.py on \(host)."; return
            }
            if readConfig && version == self.s1Version {
                if let p = a["provider"] as? String { self.s1Provider = p }
                if a.keys.contains("fallback") { self.s1Fallback = a["fallback"] as? String ?? "" }
            }
            if let k = a["key"] as? Bool { self.s1Key = k }
            if readConfig {
                self.s1Note = self.s1WriteError ? "Couldn't save a System One setting on \(host)." : ""
                self.s1WriteError = false
            } else if !cmd.hasPrefix("config --") { self.s1Note = "" }
        }
    }
    /// `decide.py test`: each model in the chain asked a question with a known answer; the result in a line.
    func testSystemOne() {
        s1Test = "Asking…"
        executor.run("\(py)/decide.py test") { [weak self] result in
            let a = result.jsonObject()
            let rows = a?["results"] as? [[String: Any]] ?? []
            self?.s1Test = a == nil ? "✗ No answer from decide.py on \(host)." : rows.isEmpty ? "Off: nothing to ask. Greenlight's own patterns decide."
                : rows.map { r in
                    let p = (r["provider"] as? String ?? "?").capitalized, ms = r["ms"] as? Int ?? 0
                    return r["ok"] as? Bool == true ? "✓ \(p) answered in \(ms) ms" : "✗ \(p): \((r["error"] as? String).map { String($0.prefix(120)) } ?? "wrong answers")"
                }.joined(separator: " · ")
        }
    }

    var isClaude: Bool { harnessOf(model) == "claude" }
    var supportsEffort: Bool { modelSupportsEffort(model) }
    /// All unanswered questions, including board-only pings shown on a workspace's card/hex.
    var openQuestions: [Question] { questions.filter { $0.answer == nil } }
    /// Unanswered questions that belong in the bell inbox, glance count, and Decision Queue (excludes board-only pings).
    var waiting: [Question] { questions.filter { $0.answer == nil && $0.inQueue } }
    /// This chat's open question for a typed reply: the newest reply with choices in the active tab on the chat's host.
    var openChatQuestion: Question? {
        openQuestions.last { !$0.ping && ($0.tabID ?? ChatTabInfo.mainID) == activeTabID && sameHost(tabOrigin($0), chatHost) }
    }
    /// Open pings that name workspaces, for the dashboard's cards/hexes (mc.bell's third argument). Includes board-only pings.
    var asked: [[String: Any]] {
        openQuestions.compactMap { q in
            guard let ws = q.ws, !ws.isEmpty else { return nil }
            var row: [String: Any] = ["id": q.id.uuidString, "text": q.text, "options": q.options, "ts": q.ts.timeIntervalSince1970, "ws": ws, "delivery": q.deliveryPolicy]
                .merging(hostFields(q)) { $1 }
            if let k = q.kind, !k.isEmpty { row["kind"] = k }
            if let dl = q.deadline { row["deadline"] = ["at": dl.at, "label": dl.label, "choice": dl.choice] }
            return row
        }
    }
    /// The host a question was asked on: a ping's outbox's (`host` for one saved before the field), a chat question's chat's.
    func askedOn(_ q: Question) -> String { q.host ?? (q.ping ? host : chatHost) }
    /// For the page's askedHere: the asking host, and whether it's `host` (a puck with no _runHost, an unmerged snapshot, is `host`'s).
    func hostFields(_ q: Question) -> [String: Any] { let h = askedOn(q); return ["host": hostNorm(h), "primary": sameHost(h, host)] }
    var askedJSON: String {
        (try? JSONSerialization.data(withJSONObject: asked, options: [.sortedKeys])).flatMap { String(data: $0, encoding: .utf8) } ?? "[]"
    }
    /// All open windows' project scopes (for app-wide banners, menu bar count, glance, and rounds; #664). Default: all projects.
    var visibleScopes: () -> [ProjectScope] = { [.all] }
    /// This Core's own window's project scope (for inbox filtering and this window's chat badge; #664). Default: all projects.
    var ownScope: () -> ProjectScope = { .all }
    /// Latest worktree list from `dash.py trees` (fallback when a workspace isn't in `pucks` yet; #664).
    var treesProvider: () -> [[String: Any]] = { [] }
    /// True once project lists and board/tree facts are loaded (or no window is narrowed), so away-hours replays don't leak on cold start (#664).
    var scopeReady: () -> Bool = { true }

    /// True when at least one open window includes the notification's project (or it belongs to no project).
    func allowsBanner(workspaces: [String]?, pingHost: String? = nil) -> Bool {
        anyScopeMatchesPing(ws: workspaces, pingHost: pingHost, in: visibleScopes(), pucks: pucks, trees: treesProvider())
    }
    /// True when this window's project selector includes the notification's project (or it belongs to no project).
    func inOwnScope(workspaces: [String]?, pingHost: String? = nil) -> Bool {
        scopeMatchesPing(ws: workspaces, pingHost: pingHost, in: ownScope(), pucks: pucks, trees: treesProvider())
    }
    /// Waiting questions scoped to this window's selected projects (plus project-less questions).
    var scopedWaiting: [Question] {
        let s = ownScope()
        if s.isAll { return waiting }
        let trees = treesProvider()
        return waiting.filter { scopeMatchesPing(ws: $0.targetWorkspaces, pingHost: askedOn($0), in: s, pucks: pucks, trees: trees) }
    }
    /// Waiting questions included by at least one open window (plus project-less questions): for menu bar count and Glance.
    var appScopedWaiting: [Question] {
        let scopes = visibleScopes()
        if scopes.isEmpty || scopes.contains(where: \.isAll) { return waiting }
        let trees = treesProvider()
        return waiting.filter { anyScopeMatchesPing(ws: $0.targetWorkspaces, pingHost: askedOn($0), in: scopes, pucks: pucks, trees: trees) }
    }
    /// Open banner-level questions included by at least one open window: drives the menu bar needs-you state and Glance (#650).
    var appScopedBannerWaiting: [Question] { appScopedWaiting.filter(\.isBannerWaiting) }
    /// Waiting questions that belong to projects outside this window's selection.
    var otherProjectWaitingCount: Int { max(0, waiting.count - scopedWaiting.count) }
    /// Questions currently shown in the native Inbox (scoped by default; all when the user clicks "Show N from other projects").
    var inboxWaiting: [Question] { inboxShowAll ? waiting : scopedWaiting }

    /// The Decision Queue's app-side gates (⌘⇧U, the dashboard's mc.decisions): waiting questions scoped to `scope`
    /// (plus project-less ones), and this Chief's calls awaiting Approve & run.
    func decisions(pingsFrom source: Core? = nil, scope: ProjectScope? = nil) -> [String: Any] {
        let now = Date()
        let effScope = scope ?? ownScope()
        let pingSource = source ?? self
        let trees = pingSource.treesProvider()
        let sourcePucks = pingSource.pucks
        let pingList: [(Question, Core)]
        if let source {
            let outbox = source.waiting.filter { $0.ping && scopeMatchesPing(ws: $0.targetWorkspaces, pingHost: source.askedOn($0), in: effScope, pucks: sourcePucks, trees: trees) }.map { ($0, source) }
            let own = waiting.filter { !$0.ping && scopeMatchesPing(ws: $0.targetWorkspaces, pingHost: askedOn($0), in: effScope, pucks: pucks, trees: treesProvider()) }.map { ($0, self) }
            pingList = (outbox + own).sorted { $0.0.ts < $1.0.ts }
        } else {
            pingList = waiting.filter { scopeMatchesPing(ws: $0.targetWorkspaces, pingHost: askedOn($0), in: effScope, pucks: pucks, trees: trees) }.map { ($0, self) }
        }
        let pings: [[String: Any]] = pingList.map { q, owner in
            let ws = q.targetWorkspaces
            var row: [String: Any] = ["id": q.id.uuidString, "text": q.text, "options": q.options, "ts": q.ts.timeIntervalSince1970, "ws": ws, "ping": q.ping, "delivery": q.deliveryPolicy]
                .merging(owner.hostFields(q)) { $1 }
            if let k = q.kind, !k.isEmpty { row["kind"] = k }
            if let s = q.suggest { row["suggest"] = ["choice": s.choice, "prob": s.prob, "count": s.count, "agree": s.agree] }
            if let dl = q.deadline { row["deadline"] = ["at": dl.at, "label": dl.label, "choice": dl.choice] }
            if q.awayHeldAt != nil { row["awayHeld"] = true }
            if q.deferredToRound == true { row["deferredToRound"] = true }
            if let br = q.bannerReason, !br.isEmpty { row["bannerReason"] = br }
            if let bsr = q.bannerShortReason, !bsr.isEmpty { row["bannerShortReason"] = bsr }
            return row
        }
        let open = msgs.filter { isPendingApproval($0, at: now) }
        let approvals: [[String: Any]] = open.map { m in
            ["id": m.id.uuidString, "ts": m.approvalsAt?.timeIntervalSince1970 ?? 0,
             "switchTo": canApprove(m) ? "" : harnessDisplayName(m.approvals.first(where: \.runnable)?.engine ?? "claude"),
             "calls": m.approvals.map { ["tool": $0.tool, "what": String($0.what.prefix(4000)), "kind": $0.kind ?? "rule", "always": $0.always ?? []] }]
        }
        var out: [String: Any] = ["pings": pings, "approvals": approvals, "busy": run != nil || clearing != 0, "claude": isClaude]
        if let pr = pingSource.pendingRound { out["round"] = ["slot": pr.slot, "settled": pr.settled] }
        out["desk"] = pingSource.deskSummaryDict()
        return out
    }
    static func jsonKey(_ d: [String: Any]) -> String {
        (try? JSONSerialization.data(withJSONObject: d, options: [.sortedKeys])).flatMap { String(data: $0, encoding: .utf8) } ?? ""
    }
    func decisionsKey(pingsFrom source: Core? = nil, scope: ProjectScope? = nil) -> String {
        Self.jsonKey(decisions(pingsFrom: source, scope: scope))
    }
    var decisions: [String: Any] { decisions(pingsFrom: nil, scope: ownScope()) }
    var decisionsKey: String { decisionsKey(pingsFrom: nil, scope: ownScope()) }
    /// The queue's Approve & run / Deny, by the reply's id (only one still waiting on a decision).
    func decideApproval(_ id: String, approve ok: Bool, always: Bool = false) {
        expireStaleApprovals()
        guard let m = msgs.first(where: { $0.id.uuidString == id && $0.decided == nil && !$0.approvals.isEmpty }) else { return }
        ok ? approve(m, always: always) : deny(m)
    }

    /// A reply typed into a notification banner.
    func notificationQuestion(_ about: String, id: UUID? = nil) -> Question? {
        if let id { return waiting.first { $0.id == id && $0.ping } }
        return waiting.first { $0.text == about }
    }
    func expiredNotification(_ about: String, reply: String) {
        let message = "That notification is no longer open. Copy your reply below to resend it.\nNotification: \(about)\nReply: \(reply)"
        msgs.append(Msg(.note, message))
        if !popoverShown() { missed += 1 }
        notify(title: name, body: "That notification is no longer open. Your reply is saved in chat.", subtitle: nil, reply: false, id: "expired:\(about)", pingKind: "expired")
    }
    func reply(to about: String, _ text: String, questionID: UUID? = nil, freeform: Bool = false, replyTo targetCore: Core? = nil) {
        let sink = targetCore.flatMap { $0.closed ? nil : $0 }
        if let questionID, !freeform {
            guard let q = notificationQuestion(about, id: questionID) else {
                (sink ?? self).expiredNotification(about, reply: text)
                return
            }
            unread = max(0, unread - 1)
            answer(q, text, replyTo: sink)
            return
        }
        guard freeform else {  // older banners have no reliable ping identity, so answer from the current bell instead
            (sink ?? self).expiredNotification(about, reply: text)
            return
        }
        unread = max(0, unread - 1)
        let q = questionID.flatMap { id in waiting.first { !$0.ping && $0.id == id } } ?? waiting.first { !$0.ping && $0.text == about }
        if let q { answer(q, text) }
        else { send("(Replying to your notification: \"\(about)\")\n\(text)", shown: text) }
    }

    private static func normChatText(_ text: String) -> String {
        text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    private static func normChatOptions(_ options: [String]) -> [String] {
        options.map(normChatText).filter { !$0.isEmpty }
    }

    private static func chatAskingParagraph(_ text: String) -> String {
        let normalized = text.replacingOccurrences(of: #"\n[ \t]*\n+"#, with: "\n\n", options: .regularExpression)
        let paras = normalized.components(separatedBy: "\n\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        return normChatText(paras.last(where: { $0.contains("?") }) ?? paras.last ?? text)
    }

    /// Exact full text, asking paragraph, and options match (whitespace-collapsed only, preserving every symbol).
    static func sameExactChatQuestion(_ a: Question, _ b: Question) -> Bool {
        let fullA = normChatText(a.text), fullB = normChatText(b.text)
        guard !fullA.isEmpty, fullA == fullB else { return false }
        let paraA = chatAskingParagraph(a.text), paraB = chatAskingParagraph(b.text)
        return !paraA.isEmpty && paraA == paraB && normChatOptions(a.options) == normChatOptions(b.options)
    }

    /// Retires open questions matching `predicate`, clearing away holds, replying state, and retracting their banners.
    @discardableResult
    private func retireOpenQuestions(where predicate: (Question) -> Bool, as finalAnswer: String,
                                     answeredAt: Date? = nil, settleDeskAt: Date? = nil,
                                     extraRetract: [String] = []) -> Bool {
        var toRetract = extraRetract
        var changed = false
        for i in questions.indices where questions[i].answer == nil && predicate(questions[i]) {
            questions[i].answer = finalAnswer
            if let answeredAt { questions[i].answeredAt = answeredAt }
            questions[i].awayHeldAt = nil
            heldBanners.removeAll { $0.questionID == questions[i].id }
            toRetract.append(contentsOf: bannerIDs(for: questions[i]))
            if replyingTo == questions[i].id { replyingTo = nil; replyText = "" }
            if let settleDeskAt, questions[i].inQueue { noteDeskSettled(at: settleDeskAt) }
            changed = true
        }
        if !toRetract.isEmpty { retractBanners(toRetract) }
        return changed
    }

    /// Retires any open chat duplicate listed in `supersededIDs` or matching `target` verbatim on `h` in the same tab, retracting its banners.
    @discardableResult
    private func supersedeChatDuplicates(matching target: Question, on h: String, supersededIDs: Set<String> = []) -> Bool {
        let targetTab = target.tabID ?? ChatTabInfo.mainID
        return retireOpenQuestions(where: { q in
            !q.ping && q.id != target.id && sameHost(askedOn(q), h) && (q.tabID ?? ChatTabInfo.mainID) == targetTab
                && (q.decisionID.map { supersededIDs.contains($0) } == true || Self.sameExactChatQuestion(q, target))
        }, as: "(superseded)")
    }

    /// Retires any open ping or chat question matching a backend decision record ID (from outbox `resolve_record`).
    @discardableResult
    func retireRecord(_ rid: String, on h: String, answer: String?, reason: String, dismissed: Bool, superseded: Bool, ts: Date = Date()) -> Bool {
        let finalAnswer: String
        if superseded { finalAnswer = "(superseded)" }
        else if dismissed { finalAnswer = "(dismissed)" }
        else if let answer, !answer.isEmpty { finalAnswer = answer }
        else { finalAnswer = "(resolved: \(reason))" }
        let matches: (Question) -> Bool = { q in
            sameHost(self.askedOn(q), h) && ((q.ping && q.record == rid) || (!q.ping && q.decisionID == rid))
        }
        // Never poison an in-flight queued chat answer when its question is superseded: if the queued turn fails, answerBack reopens it so a retry reaches the successor.
        closeSending(where: { matches($0) && !(superseded && !$0.ping) }, as: finalAnswer)
        unmarkEarlierSends(where: matches)
        // Remote outbox resolutions carry no local answeredAt (host `question_status == "already_answered"` is authoritative for remote mid-turn answers, preventing delayed events from suppressing a fresh question).
        let changed = retireOpenQuestions(where: matches, as: finalAnswer, answeredAt: nil, settleDeskAt: ts)
        if changed { onQuestionsChanged() }
        return changed
    }

    /// Answers only the selected inbox question (chip, reply field, banner reply or chat chip).
    /// `replyTo`: when an L1 window (or a banner routed to one) answers an outbox ping held by `greenlight`, its chat note/turn goes to that window's Chief.
    func answer(_ q: Question, _ text: String, send doSend: Bool = true, replyTo targetCore: Core? = nil) {
        onActive()
        let qTab = q.tabID ?? ChatTabInfo.mainID
        let same = questions.filter { !$0.ping && $0.answer == nil && $0.text == q.text && ($0.tabID ?? ChatTabInfo.mainID) == qTab && sameHost(askedOn($0), askedOn(q)) }
        let number = (same.firstIndex { $0.id == q.id } ?? 0) + 1
        let now = Date()
        for i in questions.indices where questions[i].id == q.id && questions[i].answer == nil {
            if q.ping && (doSend || text != "(dismissed)") { questions[i].sending = PendingAnswer(since: now, heldAt: questions[i].awayHeldAt) }  // a quit mid-send reconciles
            questions[i].answer = text
            if text != "(dismissed)" && text != "(superseded)" { questions[i].answeredAt = now }
            questions[i].awayHeldAt = nil
        }
        let savedHeld = heldBanners.first { $0.questionID == q.id }
        retractBanners(bannerIDs(for: q))
        if !q.ping && (doSend || text != "(dismissed)") {
            supersedeChatDuplicates(matching: q, on: askedOn(q))
        }
        if replyingTo == q.id { replyingTo = nil; replyText = "" }
        if q.answer == nil && (doSend || text != "(dismissed)") {  // a ✕ never sends, so never comes back
            answerSeq += 1
            answersSending[q.id] = (savedHeld, nil, answerSeq); answersRecorded.remove(q.id)
            if answersSending.count > 20,  // a lost turn's or a queued one Clear kept: the oldest goes, never this one
               let oldest = answersSending.filter({ $0.key != q.id }).min(by: { $0.value.at < $1.value.at })?.key {
                answersSending.removeValue(forKey: oldest)  // its saved mark stays: unconfirmed, a relaunch reconciles it if this run never hears back
            }
        }
        onQuestionsChanged()
        // a ping's reply (or its follow-up Options reply) goes to the Chief on the host that asked: its decisions.jsonl holds the question and its board the workspace
        let chatTarget = targetCore.flatMap { ($0 !== self && !$0.closed) ? $0 : nil }
        if doSend {
            let tag = q.decisionID.map { "@\($0)" } ?? ""
            let prefix = q.ping ? "(Replying to your question: " : "(Replying to your chat question #\(number)\(tag): "
            let msg = "\(prefix)\"\(q.text)\")\n\(text)", on = q.host ?? (q.ping ? host : nil)
            onAnswer(q, text, "sending", nil)
            if q.ping && !selftest { return deliver(q, text, msg, on: on ?? host, replyTo: chatTarget) }
            (chatTarget ?? self).send(msg, shown: text, on: on, answering: Answering(q: q, text: text, owner: chatTarget == nil ? nil : self),
                                      tab: q.ping ? nil : (q.tabID ?? ChatTabInfo.mainID),
                                      origin: q.ping ? nil : tabOrigin(q))
        }
        if !doSend && text == "(dismissed)" && !selftest { dismissOn([q]) }  // the ✕: autonomy.py's gate counts it against its kind
    }
    /// A ping's answer is recorded by the host that asked before anything else (decisions.py deliver, about a second, never behind a
    /// running turn): one the tick carries out starts there now with no Chief turn; Chief still gets a typed reply, or a kind only it
    /// acts on. One that didn't land, or whose question no longer stands, comes back to answer again with the reason.
    private func deliver(_ q: Question, _ text: String, _ msg: String, on h: String, replyTo chatTarget: Core? = nil) {
        _ = executor.run("\(pyCmd(on: h))/decisions.py answer", on: h, stdin: msg) { [weak self, weak chatTarget] result in
            guard let self else { return }
            let r = result.jsonObject() ?? [:]
            let sink = chatTarget.flatMap { $0.closed ? nil : $0 } ?? self
            switch result.succeeded ? r["did"] as? String : nil {
            case "tick":
                sink.msgs.append(Msg(.you, text)); sink.msgs.append(Msg(.note, r["said"] as? String ?? "Sent."))
                self.answerLanded(q, text, r["agent"] as? Bool == true ? "sent" : "done")
            case "chief":  // recorded (an id), or Chief's turn records it: Sent once it has; its turn's end is the last word
                if r["id"] != nil { self.answerRecorded(q, text) }
                sink.send(msg, shown: text, on: h, answering: Answering(q: q, text: text, recorded: r["id"] != nil, owner: sink === self ? nil : self))
            case "stale":  // closed or answered otherwise there: it stays closed here too; the dashboard offers a question written for now
                let closed = self.answersSending.removeValue(forKey: q.id)?.closed  // superseded here first: that stands over a later resolve's reason
                self.unmarkSending(q.id)
                for i in self.questions.indices where self.questions[i].id == q.id { self.questions[i].answer = closed ?? "(resolved: \(r["why"] as? String ?? "changed"))" }
                self.onAnswer(q, text, "stale", r["why"] as? String ?? "the question changed")
            default: self.answerBack(q, text, "failed", r["why"] as? String ?? noAnswer(host: h, result: result))
            }
        }
    }

    /// Settles recorded answers and reopens unrecorded cross-Core answers when a window closes or clears mid-reply (#664).
    func abandonPendingAnswers(reason: String, includeQueue: Bool = true) {
        var items = [Answering]()
        if let a = run?.answering { items.append(a) }
        if includeQueue { items.append(contentsOf: queue.compactMap(\.answering)) }
        for a in items {
            let owner = a.owner ?? self
            if a.recorded || a.owner == nil { owner.settleAnswer(a.q.id) }
            else { owner.answerBack(a.q, a.text, "failed", reason) }
        }
    }
    /// Not delivered: the question waits again, and the dashboard says why with Retry.
    /// `q` is the question as it was asked, so one away hours held keeps its hold (#643): it is still presented when they end.
    func answerBack(_ q: Question, _ text: String, _ state: String, _ why: String) {
        let held = answersSending.removeValue(forKey: q.id)
        unmarkSending(q.id)
        if let closed = held?.closed {  // resolved or superseded while it was sending: it stays closed (no queue row, no morning banner)
            for i in questions.indices where questions[i].id == q.id && questions[i].answer == text { questions[i].answer = closed }
            onAnswer(q, text, "stale", "the question closed while the answer was sending")
            return
        }
        for i in questions.indices where questions[i].id == q.id && questions[i].answer == text {
            questions[i].answer = nil
            if questions[i].awayHeldAt == nil { questions[i].awayHeldAt = q.awayHeldAt }
            if questions[i].interrupt != nil && questions[i].interrupt != q.interrupt { notify(for: questions[i]) }  // it came while the answer was on its way
        }
        if let b = held?.banner, q.awayHeldAt != nil, !heldBanners.contains(where: { $0.questionID == q.id }) {
            heldBanners.append(b)  // its own banner, not a rebuild
            trackBannerID(b.id, questionID: b.questionID, freeform: b.freeform, openChat: b.openChat, pane: b.pane)
        }
        onAnswer(q, text, state, why)
    }
    private func dismissal(_ q: Question, _ reason: String = "dismissed", ordinal: Bool = false) -> [String: Any] {
        let same = questions.filter { !$0.ping && ($0.answer == nil || $0.id == q.id) && $0.text == q.text && sameHost(askedOn($0), askedOn(q)) }
        let number = ordinal ? (same.firstIndex { $0.id == q.id } ?? 0) + 1 : 0
        return ["text": q.text, "key": q.key as Any? ?? NSNull(), "ping": q.ping, "chat": chatDirName(session: session, tab: q.tabID ?? activeTabID), "reason": reason,
                "decision_id": q.decisionID as Any? ?? NSNull(), "ordinal": number]
    }
    /// The inbox's Clear all: dismisses every waiting question currently shown in the inbox without sending (never silently clearing hidden other-project questions).
    func clearInbox() {
        let w = inboxWaiting, ids = Set(w.map(\.id))
        retractBanners(w.flatMap { bannerIDs(for: $0) })
        questions = questions.map { var q = $0; if ids.contains(q.id) { q.answer = "(dismissed)"; q.awayHeldAt = nil }; return q }  // one write, not one per question
        replyingTo = nil; replyText = ""; inboxConfirm = false; inboxPick = nil
        if !ids.isEmpty { onQuestionsChanged() }
        if !selftest { dismissOn(w, "cleared") }
    }
    /// Tells each asking host's decisions.jsonl which of its questions were dismissed (a ping from this Mac's outbox closes here).
    func dismissOn(_ qs: [Question], _ reason: String = "dismissed") {
        for (h, g) in Dictionary(grouping: qs, by: { hostNorm(askedOn($0)) }) {
            guard let d = try? JSONSerialization.data(withJSONObject: g.map { dismissal($0, reason, ordinal: qs.count == 1) }) else { continue }
            executor.run("\(pyCmd(on: h))/decisions.py dismiss", on: h, stdin: String(decoding: d, as: UTF8.self))
        }
    }
    /// The inbox row that's open: the one picked, else the oldest visible in the inbox.
    var inboxFocus: Question? { let w = inboxWaiting; return w.first { $0.id == inboxPick } ?? w.first }
    /// ✕ on the open row, then the next one opens in its place.
    func dismiss(_ q: Question) {
        let i = inboxWaiting.firstIndex { $0.id == q.id } ?? 0
        answer(q, "(dismissed)", send: false)
        let w = inboxWaiting; inboxPick = w.isEmpty ? nil : w[min(i, w.count - 1)].id
    }
    /// The inbox's keys (App's key monitor, while it's open and nothing is being typed): ↑↓ move, 1–9 answer, R reply, ⌫ dismiss,
    /// ⇧⌫ Clear all (Return confirms, Esc cancels). True = handled.
    func inboxKey(_ e: NSEvent) -> Bool {
        let m = e.modifierFlags.intersection([.command, .control, .option, .shift]), k = Int(e.keyCode), w = inboxWaiting
        if inboxConfirm {
            if m.isEmpty && (k == kVK_Return || k == kVK_ANSI_KeypadEnter) { clearInbox() }
            else if k == kVK_Escape { inboxConfirm = false } else { return false }
            return true
        }
        guard let q = inboxFocus, let i = w.firstIndex(where: { $0.id == q.id }) else { return false }
        if m == .shift && k == kVK_Delete { inboxConfirm = true; return true }
        guard m.isEmpty else { return false }
        switch k {
        case kVK_UpArrow, kVK_DownArrow: inboxPick = w[max(0, min(w.count - 1, i + (k == kVK_UpArrow ? -1 : 1)))].id
        case kVK_Delete, kVK_ForwardDelete: dismiss(q)
        case kVK_ANSI_R: replyText = ""; replyingTo = q.id
        default:
            guard let n = Int(e.charactersIgnoringModifiers ?? ""), n >= 1, n <= min(9, q.options.count) else { return false }
            answer(q, q.options[n - 1])
        }
        return true
    }

    /// Takes back an answer greenlight gave for you (autonomy.py undo): the question comes back to the inbox as a new ping.
    func undoAuto(_ q: Question) { if let aid = q.auto { undoAudit(aid, on: askedOn(q)) } }

    @Published private(set) var reopeningIDs = Set<UUID>()
    /// Why the last Reopen of an auto-cleared question failed, shown under its row until a retry or the inbox closes
    /// (one that fails after the inbox closed is there once AUTO-CLEARED is expanded again).
    @Published private(set) var reopenFailures: [UUID: ReopenFailure] = [:]
    /// How long a Reopen waits for its host: ssh's keepalives succeed while the host's script is stuck, so nothing else ends it.
    static var reopenDeadline: TimeInterval = 20

    /// Re-opens a question that was auto-cleared (`(resolved: ...)`), waiting for host confirmation before restoring it to the inbox.
    func reopenResolved(_ q: Question) {
        guard let i = questions.firstIndex(where: { $0.id == q.id }),
              let oldAnswer = questions[i].answer,
              oldAnswer.hasPrefix("(resolved:") else { return }
        let target = questions[i]
        func applyLocalReopen(on core: Core) {
            guard let idx = core.questions.firstIndex(where: { $0.id == target.id && $0.answer == oldAnswer }) else { return }
            var reopened = core.questions[idx]
            reopened.answer = nil
            reopened.deferredToRound = true
            reopened.interrupt = nil
            reopened.bannerReason = nil
            reopened.bannerShortReason = nil
            core.questions[idx] = reopened
            core.inboxPick = reopened.id
        }
        guard !selftest || sshOverride != nil else { applyLocalReopen(on: self); return }
        guard reopeningIDs.insert(target.id).inserted else { return }
        reopenFailures[target.id] = nil
        let h = hostNorm(askedOn(target))
        let payload: [String: Any] = [
            "record": target.record as Any? ?? NSNull(),
            "decision_id": (target.record ?? target.decisionID) as Any? ?? NSNull(),
            "key": target.key as Any? ?? NSNull(),
            "text": target.text,
            "ping": target.ping,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload) else {
            reopeningIDs.remove(target.id)
            reopenFailures[target.id] = ReopenFailure(why: nil, exit: 0, host: h)
            return
        }
        var out = "", settled = false
        func fail(_ failure: ReopenFailure, on core: Core) {
            guard core.questions.contains(where: { $0.id == target.id && $0.answer == oldAnswer }) else { return }
            core.reopenFailures[target.id] = failure  // in the row itself: the activity log is off unless Verbose is on
            core.log(.chief, core.name, .status, "Couldn't reopen auto-cleared question: \(failure.detail)")
        }
        let proc = ssh("\(pyCmd(on: h))/decisions.py reopen", on: h, stdin: String(decoding: data, as: UTF8.self), onLine: { out += $0 }, onExit: { [weak self] rc in
            guard let self, !settled else { return }
            settled = true
            self.reopeningIDs.remove(target.id)
            let r = out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
            if rc == 0 && (r["ok"] as? Bool) == true {
                applyLocalReopen(on: self)
                return
            }
            fail(ReopenFailure(why: r["why"] as? String, exit: rc, host: h), on: self)
        })
        guard !settled else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + Core.reopenDeadline) { [weak self] in
            guard !settled else { return }
            settled = true  // a late exit is ignored; if the host did reopen it, the retry says so (already_open)
            if proc.isRunning { proc.terminate() }  // a Process that never launched throws on terminate()
            guard let self else { return }
            self.reopeningIDs.remove(target.id)
            fail(ReopenFailure(why: ReopenFailure.timedOut, exit: 0, host: h), on: self)
        }
    }

    /// autonomy.py's anti-slop gate for a question nobody asked for (the idle check-in, the watch): may it interrupt now?
    /// Only a clear "held" stops it: a host that can't say (ssh down, a checkout without autonomy.py) lets it through.
    func gate(_ kind: String, text: String, _ go: @escaping (Bool, String) -> Void) {
        executor.run("\(py)/autonomy.py gate --kind \(shellQuote(kind)) \(shellQuote(text))") { [weak self] result in
            let j = result.jsonObject()
            let held = result.exitCode == 1 && ((j?["ok"] as? Bool).map { !$0 } ?? result.stdout.contains("\"ok\": false"))
            if held, let self { self.log(.chief, self.name, .status, "\(kind) held by the ping gate: \(result.stdout)") }
            go(!held, normalizeDelivery(j?["delivery"] as? String))
        }
    }

    /// Only the issuing provider can receive an approved call's output.
    func canApprove(_ m: Msg) -> Bool {
        let live = m.approvals.filter(\.runnable)
        return !live.isEmpty && live.allSatisfy { ($0.engine ?? "claude") == harnessOf(model) && (!$0.needsClaude || isClaude) }
    }

    private func acceptApproval(_ r: Run) {
        guard let pending = r.pendingApproval else { return }
        r.pendingApproval = nil
        pending.card.decided = pending.decision
        approvalsRev &+= 1
        if isActiveTab(r.tabID, on: r.originHost) {
            msgs.append(Msg(.you, r.question))
            saveTranscript()
        } else if let bg = tabStates[tabStateKey(r.tabID, on: r.originHost)] {
            bg.msgs.append(Msg(.you, r.question))
            saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: r.tabID, on: r.originHost))
        }
    }

    /// Approve & run: Greenlight runs each approved command exactly as shown and Chief's next turn gets the output; a rule
    /// call is allowed on that turn only (chat.py send --approve). always: also keep the commands' prefix rules for good.
    func approve(_ m: Msg, always: Bool = false) {
        expireStaleApprovals()
        let h = m.host ?? chatHost
        guard run == nil, clearingCount(on: h) == 0, m.decided == nil, canApprove(m) else { return }
        let live = m.approvals.filter(\.runnable)
        let keep = always ? live.flatMap { $0.always ?? [] } : []
        active()
        let list = live.map { "`\($0.what)`" }.joined(separator: ", ")
        let shown = (keep.isEmpty ? "Approved: " : "Always allowed: ") + live.map(\.what).joined(separator: ", ")
        let body = "(Greenlight, not typed by the user: they approved what your last turn was denied: \(list). An approved command "
            + "Greenlight has already run for you, its output below; any other approved call is allowed for this turn only: make it now as it was. "
            + "Then carry on with what they asked.)"
        let flags = " --approve " + shellQuote(live.map(\.id).joined(separator: ",")) + (keep.isEmpty ? "" : " --always")
        let onChat = sameHost(h, chatHost)
        let r = Run(shown, on: h)
        r.pendingApproval = (m, keep.isEmpty ? "approved" : "always")
        if !onChat { r.meterStale = true }
        start(r, chatSend(on: h, scoped: onChat) + flags, tellDone: onChat, stdin: onChat && voice.on ? voiceNote + body : body)
    }

    /// Deny: the calls stay denied; Chief hears it with the next message.
    func deny(_ m: Msg) {
        let h = m.host ?? chatHost
        guard run == nil, clearingCount(on: h) == 0, m.decided == nil, !m.approvals.isEmpty else { return }
        active()
        m.decided = "denied"
        approvalsRev &+= 1
        saveTranscript()
        if sameHost(h, chatHost) {
            keepDone(doneSince + [Core.deniedLine(m.approvals.map(\.what))])
        }
        next()
    }

    /// An answer chip under a message in the chat.
    func choose(_ m: Msg, _ option: String) {
        if let q = question(for: m), q.answer == nil { answer(q, option) } else { send(option, on: m.host) }
    }

    /// The inbox question a chat reply asked: the same text, else (the question saved in other words) the newest reply offering the same choices.
    /// Indexed per `msgs`/`questions` revision so `ChatView` renders in O(1) per message instead of O(M×Q).
    func question(for m: Msg) -> Question? {
        guard !m.options.isEmpty else { return nil }
        if let cache = questionCache { return cache[m.id] }
        var map = [UUID: Question]()
        let chatQs = questions.filter { !$0.ping && ($0.tabID ?? ChatTabInfo.mainID) == activeTabID }
        if !chatQs.isEmpty {
            var lastByHost = [String: Msg]()
            var used = Set<UUID>()
            for msg in msgs where !msg.options.isEmpty {
                lastByHost[hostNorm(msg.host ?? chatHost)] = msg
            }
            for msg in msgs.reversed() where !msg.options.isEmpty {
                let mh = hostNorm(msg.host ?? chatHost)
                if let q = chatQs.last(where: { $0.text == msg.text && hostNorm($0.host ?? chatHost) == mh && !used.contains($0.id) }) {
                    map[msg.id] = q
                } else if lastByHost[mh] === msg,
                          let q = chatQs.last(where: { $0.options == msg.options && hostNorm($0.host ?? chatHost) == mh && !used.contains($0.id) }) {
                    map[msg.id] = q
                }
                if let q = map[msg.id] { used.insert(q.id) }
            }
        }
        questionCache = map
        return map[m.id]
    }

    /// Mic button / voice shortcut: start recording, or stop and transcribe into the input box (not sent).
    var startingVoice = false
    func toggleVoice() {
        if Voice.live != nil { return }  // voice mode has the mic, or is about to (any window's)
        if recording != nil { stopVoice() } else if !transcribing && !startingVoice { startVoice() }
    }

    func startVoice() {
        startingVoice = true
        AVCaptureDevice.requestAccess(for: .audio) { [weak self] ok in DispatchQueue.main.async {
            guard let self else { return }
            self.startingVoice = false
            guard self.recording == nil, !self.transcribing, Voice.live == nil else { return }  // voice mode (any window's) took the mic meanwhile
            guard ok else { return self.msgs.append(Msg(.note, "Microphone access is off: System Settings → Privacy & Security → Microphone → Greenlight.")) }
            guard let d = Dictation(meter: { [weak self] l in if let self, self.recording != nil { self.levels = Array(self.levels.dropFirst()) + [l] } }, lost: { [weak self] in
                guard let self, self.recording != nil else { return }
                self.msgs.append(Msg(.note, "Dictation stopped: the microphone changed and didn't come back. Here's what it heard until then."))
                self.stopVoice()
            }) else { return self.msgs.append(Msg(.note, "Couldn't start the microphone.")) }
            self.recorder = d
            self.recording = Date()
        }}
    }

    func stopVoice() {
        startingVoice = false
        let url = recorder?.url
        recorder?.stop()  // the WAV is whole before transcribe reads it
        recorder = nil
        recording = nil
        levels = levels.map { _ in 0 }
        guard let url else { return }
        transcribing = true
        transcribe(url, engine: engine) { [weak self] text, err in DispatchQueue.main.async {
            guard let self else { return }
            self.transcribing = false
            if let text, !text.isEmpty {
                self.input += (self.input.isEmpty ? "" : " ") + text
                if let err { self.msgs.append(Msg(.note, "Voice: \(err); kept what it heard.")) }
            } else { self.msgs.append(Msg(.note, "Voice: \(err ?? "heard nothing").")) }
        }}
    }

    func doneNaming() {
        name = AppSettings.normalizedAssistantName(name)
        editingName = false
    }

    func submit() {
        let t = input.trimmingCharacters(in: .whitespacesAndNewlines), fs = files
        guard !t.isEmpty || !fs.isEmpty else { return }  // files alone are a message
        if reading > 0 { return fileSays("Still reading your files: send in a moment.") }
        if sendAsking != nil {  // the page still reads a "send …": Chief could hear the two the wrong way round, so this one stays in the composer
            return input == sendRaw && fs.isEmpty ? () : fileSays("Still reading your last message: send in a moment.")
        }
        if !sendSaid(input) { submitNow(input, fs) }
    }
    /// What Return took goes into the history and out of the composer. Anything typed since stays there, unsent.
    func took(_ raw: String) {
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if !t.isEmpty && raw.first?.isWhitespace != true { sent = [Sent(t: t, at: Date())] + sent.filter { $0.t != t }.prefix(499) }  // ignorespace
        guard input == raw else { return }
        input = ""
        if vim { vimKeys.mode = vimStart }
    }
    func submitNow(_ raw: String, _ fs: [ChatFile], answers: Bool = true) {  // answers: false when the question open now came after its Return
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        newerMessage()  // a newer message, even one dwim answers itself or sends a moment later
        took(raw)
        if files.count == fs.count { files = []; fileNote = ""; refused = [] }  // the composer showed them; ones added since stay for the next message
        let q = t.isEmpty ? nil : openChatQuestion
        let option = !answers ? nil : q.flatMap { pickedOption($0.options, t) }
        let replies = msgs.filter { $0.role == .greenlight && !$0.failed && sameHost($0.host ?? chatHost, chatHost) }
        let justAsked = replies.last.map { $0.asksPlainly || $0.questionExpired || q != nil && !$0.options.isEmpty } ?? false  // what comes next may answer it
        if !justAsked && option == nil && fs.isEmpty && attached.allSatisfy(\.sent) && dwimCandidate(t) {  // a board command: done now, or Chief's if dwim.py won't
            let originTab = activeTabID, originHost = chatHost
            return dwim(t, source: "chat") { [weak self] note in
                guard let self, !self.closed, self.tabExists(originTab, on: originHost) else { return }
                self.send(note + t, shown: t, tab: originTab, origin: originHost)
            }
        }
        // Typing one of its options answers it now, when no question without a card (no options, or expired) came after it: only chat.py knows
        // if that one is over. Then, and for anything else, it goes as it is: decisions.py chat_pick or Chief's mark says what it answered.
        let newest = replies.last { $0.asksPlainly || $0.questionExpired || question(for: $0).map { $0.answer == nil } ?? false }
        if let q, let option, fs.isEmpty, newest?.options.isEmpty != true { answer(q, option) } else { send(t, files: fs) }
    }

    var hmatches: [(s: Sent, pos: [Int])] {
        guard let q = hq?.trimmingCharacters(in: .whitespaces), !q.isEmpty else { return sent.prefix(8).map { ($0, []) } }
        let ms: [(s: Sent, pos: [Int], score: Int, i: Int)] = sent.enumerated().compactMap { i, e in fuzzy(q, e.t).map { (e, $0.pos, $0.score, i) } }
        return ms.sorted { $0.score != $1.score ? $0.score > $1.score : $0.i < $1.i }.prefix(50).map { ($0.s, $0.pos) }
    }
    /// What ↑ walks: with a typed draft, only prompts starting with it (zsh's up-line-or-beginning-search).
    var walk: [Sent] { let pre = hp == -1 ? input : hsaved; return sent.filter { $0.t.hasPrefix(pre) && $0.t != pre } }
    func recall(_ i: Int) -> Bool {
        let w = walk
        guard i >= -1, i < w.count else { return false }
        if hp == -1 { hsaved = input }
        recalling = true; input = i == -1 ? hsaved : w[i].t; recalling = false
        hp = i; toEnd = true
        return true
    }
    func useHist(_ t: String?) { hq = nil; if let t { input = t; toEnd = true } }
    /// ↑↓ and ⌃R in the chat field, and the search field's keys while ⌃R is open. True = handled.
    func historyKey(_ e: NSEvent, _ tv: NSTextView) -> Bool {
        if editingName || inboxOpen || settingsOpen { return false }
        let m = e.modifierFlags.intersection([.command, .control, .option, .shift]), k = Int(e.keyCode), ctrl = m == .control
        if hq != nil {
            let ms = hmatches, n = ms.count
            if (m.isEmpty && k == kVK_DownArrow) || (ctrl && (k == kVK_ANSI_R || k == kVK_ANSI_N)) { hsel = n > 0 ? (hsel + 1) % n : 0 }
            else if (m.isEmpty && k == kVK_UpArrow) || (ctrl && (k == kVK_ANSI_P || k == kVK_ANSI_S)) { hsel = n > 0 ? (hsel - 1 + n) % n : 0 }
            else if m.isEmpty && [kVK_Return, kVK_ANSI_KeypadEnter, kVK_Tab].contains(k) { useHist(hsel < n ? ms[hsel].s.t : nil) }
            else if k == kVK_Escape || (ctrl && k == kVK_ANSI_G) { useHist(nil) }
            else { return false }
            return true
        }
        if ctrl && k == kVK_ANSI_R { hsel = 0; hq = ""; return true }
        let s = tv.string as NSString, r = tv.selectedRange()
        // readline keys macOS lacks. ⌃U/⌃W kill through the mark, so ⌃Y yanks them like the built-in ⌃K
        if ctrl && (k == kVK_ANSI_U || k == kVK_ANSI_W) {
            let before = s.substring(to: r.location) as NSString
            let nl = before.range(of: "\n", options: .backwards).location
            let from = k == kVK_ANSI_U ? (nl == NSNotFound ? 0 : nl + 1)
                : before.range(of: #"\S*\s*$"#, options: .regularExpression).location
            if from < r.location {
                tv.setSelectedRange(NSRange(location: from, length: 0)); tv.setMark(nil)
                tv.setSelectedRange(NSRange(location: r.location, length: 0)); tv.deleteToMark(nil)
            }
            return true
        }
        if ctrl && k == kVK_ANSI_C { if input.isEmpty && run != nil { stop() } else { input = "" }; return true }  // empty field: stop the reply
        if m == .option && k == kVK_ANSI_Period, let w = sent.first?.t.split(whereSeparator: \.isWhitespace).last {  // ⌥. : last word of the previous prompt
            tv.insertText(String(w), replacementRange: tv.selectedRange()); return true
        }
        guard m.isEmpty else { return false }
        if k == kVK_Return || k == kVK_ANSI_KeypadEnter, let last = sent.first?.t {  // like bash's histverify: see !! / !$ expanded, ↵ again sends
            let x = expandBang(input, last)
            if x != input { input = x; toEnd = true; return true }
        }
        // ↑ only from the first line, ↓ only from the last
        if k == kVK_UpArrow, !s.substring(to: r.location).contains("\n") { return recall(hp + 1) }
        if k == kVK_DownArrow, hp >= 0, !s.substring(from: NSMaxRange(r)).contains("\n") { return recall(hp - 1) }
        if k == kVK_Escape, hp >= 0, !vim { return recall(-1) }
        return false
    }

    /// A turn said out loud in voice mode. It goes through the queue, in the order said, with the files waiting in the composer
    /// (dropped, pasted or picked on the stage) as a typed message does. Files still being read hold it until they land or fail
    /// (a promised file gives up after 30 s); then it takes the tray as it goes. Clear cancels it like any queued message, and so do
    /// "stop" and "bye" while it waits on a file (during an answer, "stop" stops the answer and what was said after still goes).
    func spoken(_ text: String, note: String = "", call: String? = nil) {
        if reading > 0 { queue.append(Queued(text: text, spoken: true, waits: true, note: note, call: call)) }
        else { queue.append(Queued(text: text, files: files, spoken: true, refused: refused, note: note, call: call)); files = []; refused = [] }  // a later drop is for a later turn
        if reading > 0 && run == nil && clearing == 0 { voice.wait("Reading your file", "It goes with what you said, once it's read.") }
        next()
    }
    /// The next queued message, when nothing is running: a spoken one waits for files still being read, and a clearing host holds only its own turns.
    func next(forTab tabID: String? = nil, on originHost: String? = nil) {
        let tid = tabID ?? activeTabID, origin = originHost ?? chatHost
        let active = isActiveTab(tid, on: origin)
        let tabReading = readingCount(forTab: tid, on: origin)
        if active {
            guard run == nil else { return }
            var blockedHosts = Set<String>()
            guard let i = queue.firstIndex(where: { q in
                let h = hostNorm(q.on ?? origin)
                let rt = sameHost(h, origin) ? tid : ChatTabInfo.mainID
                if clearingCount(on: h, tab: rt) > 0 || blockedHosts.contains(h) { return false }
                if q.waits && tabReading > 0 { blockedHosts.insert(h); return false }
                return true
            }) else { return carryOn() }  // nothing to send: one held back by the turn that just ended
            let q = queue.remove(at: i)
            let fs = q.waits ? files : q.files, no = q.waits ? refused : q.refused
            if q.waits { files = []; refused = [] }
            let told = no.isEmpty ? "" : "(Greenlight, not said by the user: files they tried to attach weren't: \(no.joined(separator: " ")) Tell them briefly.)\n"
            send(told + q.note + q.text, shown: q.display, files: fs, spoken: q.spoken, on: q.on, call: q.call, answering: q.answering, tab: tid, origin: origin)
            return
        }
        guard let bg = tabStates[tabStateKey(tid, on: origin)], bg.run == nil else { return }
        var blockedHosts = Set<String>()
        guard let i = bg.queue.firstIndex(where: { q in
            let h = hostNorm(q.on ?? origin)
            let rt = sameHost(h, origin) ? tid : ChatTabInfo.mainID
            if clearingCount(on: h, tab: rt) > 0 || blockedHosts.contains(h) { return false }
            if q.waits && tabReading > 0 { blockedHosts.insert(h); return false }
            return true
        }) else { return }
        let q = bg.queue.remove(at: i)
        let fs = q.waits ? bg.files : q.files, no = q.waits ? bg.refused : q.refused
        if q.waits { bg.files = []; bg.refused = [] }
        let told = no.isEmpty ? "" : "(Greenlight, not said by the user: files they tried to attach weren't: \(no.joined(separator: " ")) Tell them briefly.)\n"
        send(told + q.note + q.text, shown: q.display, files: fs, spoken: q.spoken, on: q.on, call: q.call, answering: q.answering, tab: tid, origin: origin)
    }

    /// on: the host whose Chief takes this turn (an inbox ping's, which may not be the one the chat is switched to); nil: chatHost.
    /// tab: the tab this message belongs to (nil: the currently selected tab). origin: the host that owns `tab` (nil: chatHost).
    func send(_ text: String, shown: String? = nil, files fs: [ChatFile] = [], spoken: Bool = false, on target: String? = nil, call: String? = nil,
              answering: Answering? = nil, tab targetTab: String? = nil, origin targetOrigin: String? = nil) {
        active()
        let destOrigin = targetOrigin ?? chatHost
        let destTab = targetTab ?? activeTabID
        let active = isActiveTab(destTab, on: destOrigin)
        let tabKnownClosed = !active && (session > 0 || syncedTabHosts.contains(hostNorm(destOrigin))) && !tabExists(destTab, on: destOrigin)
        if tabKnownClosed {
            if let a = answering {
                let owner = a.owner ?? self
                if a.recorded || a.owner == nil { owner.settleAnswer(a.q.id) }
                else { owner.answerBack(a.q, a.text, "failed", "tab was closed") }
            }
            return
        }
        let h = target ?? destOrigin
        let remoteTab = sameHost(h, destOrigin) ? destTab : ChatTabInfo.mainID
        if active {
            if answering == nil { retractChatBanners() }
            newerMessage()  // a newer message: the user moved on, or told Chief themselves
            if run != nil || clearingCount(on: h, tab: remoteTab) > 0 {
                queue.append(Queued(text: text, shown: shown, files: fs, spoken: spoken, on: target, call: call, answering: answering))
                return
            }  // after Clear's `new`: it deletes attachments
            expireApprovals(as: "expired_replaced", save: false, only: { sameHost($0.host ?? destOrigin, h) })
            let you = [shown ?? text, fs.map { "📎 \($0.name)" }.joined(separator: "  ")].filter { !$0.isEmpty }.joined(separator: "\n")
            if answering == nil && !(shown?.isEmpty ?? false) {
                autoTitleTabIfNeeded(destTab, message: shown ?? text, on: destOrigin)
            }
            msgs.append(Msg(.you, you))
            if !sameHost(h, destOrigin) {  // the asking host's Chief gets the bare reply decisions.heard matches: not this chat's hexes, focus, --done or --only
                msgs.append(Msg(.note, "Answered on \(hostDisplayName(h)), where the question was asked."))
                let r = Run(shown ?? text, on: h); r.spoken = spoken; r.handOff = call; r.meterStale = true; r.answering = answering
                return start(r, chatSend(on: h, scoped: false, tab: ChatTabInfo.mainID), tellDone: false, stdin: text, tab: destTab, origin: destOrigin)
            }
            var payload = voice.on ? voiceNote + text : text
            let new = attached.filter { !$0.sent }  // each docked hex goes over once; the chat session keeps it
            if !new.isEmpty {
                payload = "The user dragged these workspaces from the dashboard into the chat; this message is about them:\n"
                    + new.map(\.text).joined(separator: "\n") + "\n\n" + payload
                for i in attached.indices { attached[i].sent = true }
            }
            if !focus.isEmpty && focus != focusSent {  // only when it changed: the chat session remembers the last one
                payload = "(Greenlight, not typed by the user: they were last in \(focus). \"This\", \"here\" or \"it\" likely means that.)\n" + payload
                focusSent = focus
            }
            if fs.isEmpty {
                let r = Run(shown ?? text, on: h); r.spoken = spoken; r.handOff = call; r.answering = answering
                return start(r, chatSend(on: h, tab: destTab), stdin: payload, tab: destTab, origin: destOrigin)
            }
            // chat.py send --attach: the message and the files as one JSON object (attach.py)
            let body = (try? JSONSerialization.data(withJSONObject: ["text": payload, "files": fs.map(\.json)])).map { String(decoding: $0, as: UTF8.self) } ?? ""
            let r = Run(you, on: h); r.files = fs; r.text = shown ?? text; r.spoken = spoken; r.handOff = call; r.answering = answering
            start(r, chatSend(on: h, tab: destTab) + " --attach", stdin: body, tab: destTab, origin: destOrigin)
            return
        }
        // Background tab (same host or another host): preserves full queue, attachments, and origin host
        let bg = ensureTabState(destTab, on: destOrigin)
        if bg.run != nil || clearingCount(on: h, tab: remoteTab) > 0 {
            bg.queue.append(Queued(text: text, shown: shown, files: fs, spoken: spoken, on: target, call: call, answering: answering))
            return
        }
        expireApprovalsIn(bg, tabID: destTab, originHost: destOrigin, as: "expired_replaced", save: false, only: { sameHost($0.host ?? destOrigin, h) })
        let you = [shown ?? text, fs.map { "📎 \($0.name)" }.joined(separator: "  ")].filter { !$0.isEmpty }.joined(separator: "\n")
        if answering == nil && !(shown?.isEmpty ?? false) {
            autoTitleTabIfNeeded(destTab, message: shown ?? text, on: destOrigin)
        }
        bg.msgs.append(Msg(.you, you))
        let onChat = sameHost(h, destOrigin)
        if !onChat { bg.msgs.append(Msg(.note, "Answered on \(hostDisplayName(h)), where the question was asked.")) }
        saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: destTab, on: destOrigin))
        let payload = (onChat && spoken && voice.on) ? voiceNote + text : text
        if fs.isEmpty {
            let r = Run(shown ?? text, on: h); r.spoken = spoken; r.handOff = call; r.answering = answering; r.meterStale = !onChat
            start(r, chatSend(on: h, scoped: onChat, tab: remoteTab), tellDone: onChat, stdin: payload, tab: destTab, origin: destOrigin)
            return
        }
        let body = (try? JSONSerialization.data(withJSONObject: ["text": payload, "files": fs.map(\.json)])).map { String(decoding: $0, as: UTF8.self) } ?? ""
        let r = Run(you, on: h); r.files = fs; r.text = shown ?? text; r.spoken = spoken; r.handOff = call; r.answering = answering; r.meterStale = !onChat
        start(r, chatSend(on: h, scoped: onChat, tab: remoteTab) + " --attach", tellDone: onChat, stdin: body, tab: destTab, origin: destOrigin)
    }

    private func expireApprovalsIn(_ bg: ChatTabState, tabID: String, originHost: String, as reason: String = "expired",
                                   save: Bool = true, only: (Msg) -> Bool = { _ in true }) {
        var changed = false
        for o in bg.msgs where o.decided == nil && !o.approvals.isEmpty && only(o) { o.decided = reason; changed = true }
        if changed {
            approvalsRev &+= 1
            if save { saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: tabID, on: originHost)) }
        }
    }

    // The idle check-in: at the Mac but nothing done in Greenlight (chat, a card's button, typing in a Basement terminal) for
    // checkInMins, greenlight asks the chat what to work on next, once per quiet stretch.
    // ponytail: work outside Greenlight (an editor, a browser) doesn't count; count pushes from the scan if it nags then
    var checkInMins: Int { get { settings.checkInMins } set { settings.checkInMins = newValue } }
    var onSubSessionActive: () -> Void = { delegate.greenlight.active() }
    var onActive: () -> Void = {}
    var lastActive = Date(), checkedIn = false
    func active() { lastActive = Date(); checkedIn = false; onActive(); if session > 0 { onSubSessionActive() } }  // the check-in is the main chat's
    /// Something else already has the chat (a turn, a Clear, queued messages, an approval or its own open question): hold the check-in.
    var checkInHeld: Bool { run != nil || clearing != 0 || !queue.isEmpty || hasPendingApproval || hasOpenChatQuestion }
    func checkIn() {
        expireStaleApprovals()
        let atMac = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: ~0)!) < 120
        guard checkInMins > 0, !checkedIn, !checkInHeld, atMac, Date().timeIntervalSince(lastActive) > Double(checkInMins * 60) else { return }
        checkedIn = true
        let activityAt = lastActive
        gate("check-in", text: "Idle check-in after \(checkInMins) minutes without Greenlight activity; ask what workspace to work on next") { [weak self] ok, delivery in
            guard let self, ok, self.checkedIn, self.lastActive == activityAt, self.checkInMins > 0,
                  Date().timeIntervalSince(self.lastActive) > Double(self.checkInMins * 60) else { return }
            self.expireStaleApprovals()
            guard !self.checkInHeld else {
                self.checkedIn = false  // the timer can retry after the competing work finishes
                return
            }
            self.checkInTurn(delivery: delivery)
        }
    }
    private func checkInTurn(delivery: String) {
        msgs.append(Msg(.note, "Nothing done here in \(checkInMins) minutes: asking what's next."))
        let r = Run("What to work on next", on: chatHost); r.checkIn = true; r.delivery = delivery
        start(r, chatSend, stdin:
            "(Greenlight's idle check-in, not typed by the user: they're at their Mac but haven't done anything in Greenlight for \(checkInMins) minutes.) "
            + "From the board, suggest which 1–3 workspaces they should work on next, most valuable first: for each, where it is in its lifecycle, "
            + "why now, and the one next action, with its MR link. A few lines. End with an Options line naming the workspaces.")
    }

    // The watch: a workspace that newly needs the user gets the chat a quiet turn, and it asks only if it's worth asking.
    var watch: Bool { get { settings.watch } set { settings.watch = newValue } }
    var focus = "", focusSent = ""  // the window you were last in, described for Chief (noteFocus)
    // The projects this Chief's window shows (its own pick; the main one's: the floor that's up) as JSON, while it's up: Chief's BOARD
    // and the watch have only these. nil: every project (none picked, or no window up: you're in the menubar alone). App.pickScope.
    var scope: () -> String? = { nil }
    var chatSend: String { chatSend(on: chatHost) }
    func chatSend(on h: String, scoped: Bool = true, tab: String? = nil) -> String {
        let only = (scoped ? scope() : nil).map { " --only \(shellQuote($0))" } ?? ""
        let fbs = fallbackCLIArgs(activeChatFallbacks, explicit: modelFallbacks != nil)
        let peers = isLocalHost(h) && !isLocalHost(host) ? "GREENLIGHT_PEERS=\(shellQuote(host)) " : ""  // Chief on the Mac sees the server's workspaces (peers.py, #292)
        return "\(peers)\(chief(on: h, tab: tab)) send --model \(shellQuote(model)) --effort \(shellQuote(effort))\(fbs) --name \(shellQuote(name))" + only + (verbose ? " --verbose" : "")
    }
    var pucks: [[String: Any]] = [] { didSet { pucksRev &+= 1 } }  // the latest snapshot's workspaces
    var picks = 0  // the newest highlight asked for
    @Published var agents: [Agent] = []  // the agents in your workspaces: the activity feed is live while one works
    var needs: [String: String]?, fresh = [String: String](), watchedAt = Date.distantPast
    func watched(_ pucks: [[String: Any]]) {
        let (now, new) = newNeeds(needs, pucks)
        needs = now
        fresh = fresh.merging(new) { $1 }.filter { now[$0.key] != nil }  // one that stopped needing you before the turn is dropped
        watchTurn()
    }
    func watchTurn() {  // ponytail: one turn per 5 minutes at most, everything new batched; a knob if it nags or lags
        expireStaleApprovals()
        guard watch, !fresh.isEmpty, run == nil, clearing == 0, queue.isEmpty, !hasPendingApproval,
              Date().timeIntervalSince(watchedAt) > 300 else { return }
        let (ask, hold) = inScope(fresh, pucks, scope())  // another project's waits: the chat speaks for the windows you're in
        guard !ask.isEmpty else { return }
        watchedAt = Date()
        let list = ask.sorted { $0.key < $1.key }.map { "- \($0.key): \($0.value)" }.joined(separator: "\n")
        fresh = hold
        gate("watch", text: list) { [weak self] ok, delivery in  // score the new workspaces before the watch interrupts
            guard let self else { return }
            guard ok, self.watch else {
                let current = Dictionary(uniqueKeysWithValues: ask.keys.compactMap { name in self.needs?[name].map { (name, $0) } })
                self.fresh = current.merging(self.fresh) { $1 }  // a held watch can retry if the gate's history changes
                return
            }
            let current = Dictionary(uniqueKeysWithValues: ask.keys.compactMap { name in self.needs?[name].map { (name, $0) } })
            let (visible, deferred) = inScope(current, self.pucks, self.scope())
            self.fresh = deferred.merging(self.fresh) { $1 }  // a scope change must not consume another project's news
            guard !visible.isEmpty else { return }
            self.expireStaleApprovals()
            guard self.run == nil, self.clearing == 0, self.queue.isEmpty, !self.hasPendingApproval else { self.fresh = visible.merging(self.fresh) { $1 }; return }
            let liveList = visible.sorted { $0.key < $1.key }.map { "- \($0.key): \($0.value)" }.joined(separator: "\n")
            let r = Run("Watching the workspaces", on: chatHost); r.watch = true; r.delivery = delivery
            self.start(r, self.chatSend, stdin:
                "(Greenlight's watch, not typed by the user: these workspaces just started needing the user.)\n\(liveList)\n"
                + "Look into them (refresh the workspaces if the board is stale). If one needs a decision or an answer only the user can give, "
                + "ask one short question about it, with its MR link and a final Options line. Otherwise reply exactly: (nothing)")
        }
    }

    // A provider switch resets the meter even when that provider has a session to compact.
    var canCompact: Bool { run == nil && clearing == 0 }

    func compact() {
        guard canCompact else { return }
        let only = scope().map { " --only \(shellQuote($0))" } ?? ""  // the window's session, the one `send` resumes (#168)
        start(Run("Compact context", on: chatHost), "\(chief) compact --model \(shellQuote(model))" + only, tellDone: false, stdin: "")
    }

    @Published private var clearingByTab = [String: Int]()  // per-(session, runHost, tab) `chat.py new`s in flight (never swapped across tabs)
    var clearing: Int { clearingCount(on: chatHost) }
    func clearingCount(on targetHost: String, tab: String? = nil) -> Int {
        clearingByTab[clearingKey(tab: tab ?? activeTabID, runHost: targetHost)] ?? 0
    }
    private(set) var chatEpoch = 0  // bumped on clear/switchProject so late DWIM replies don't land in the new chat

    private func resetLocalState(keepQueue: Bool, clearAttached: Bool, note: String) {
        chatEpoch += 1
        sendAsking = nil  // a "send …" the page is still reading: it stays in the composer, never a message to the new conversation
        pointed = nil
        canvas.reset()  // a new conversation starts without the last one's canvas, its cards included (#208)
        dwimStore.cancelPlans()
        dwimStore.cancelPendingLaunches()
        abandonPendingAnswers(reason: "chat cleared before sending", includeQueue: !keepQueue)
        if let r = run { r.files = []; keepDone(r.told + doneSince); r.told = []; stop(); run = nil }  // discard late events from the cleared conversation; the new one hears its buttons
        removePendingTurn(tabID: activeTabID, originHost: chatHost, lost: false)
        removePendingTurn(tabID: activeTabID, originHost: chatHost, lost: true)
        if !keepQueue { queue = [] }
        refused = []  // about the old conversation's files
        if clearAttached {
            let old = attached
            attached = []
            for a in old { unattach?(a.id) }
        } else {
            for i in attached.indices { attached[i].sent = false }  // the new conversation hasn't seen them
        }
        msgs = [Msg(.note, note)]
        savedScroll = nil; scrollSaveWork?.cancel(); scrollSaveWork = nil; ud.removeObject(forKey: tabScrollKey(for: activeTabID, on: chatHost))
        focusSent = ""  // the new conversation hasn't heard where you are
        picks += 1; light([], false)  // nor lit anything
        if voice.on { voice.wait("Listening", note); if !keepQueue { voice.dropPending() }; voice.turnsGone() }
        questions.removeAll { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == activeTabID && sameHost(tabOrigin($0), chatHost) }  // this tab's conversation is gone
        retractChatBanners()
        heldBanners.removeAll { $0.freeform }  // its turns' held banners too: a reply would reach the new conversation
        let chats = Set(questions.filter { !$0.ping }.map(\.id))  // an answer to its question still queued: a failure leaves it closed, unheld
        answersSending = Dictionary(uniqueKeysWithValues: answersSending.map { id, a in
            (id, chats.contains(id) ? (nil, a.closed ?? "(cleared)", a.at) : a)
        })
        context = 0; window = 0  // the next harness reports its own window
    }

    private func clearBackgroundTab(_ tid: String, on originHost: String, keepQueue: Bool, note: String) {
        let bg = ensureTabState(tid, on: originHost)
        if let r = bg.run {
            r.files = []
            bg.doneSince = Core.boundDone(r.told + bg.doneSince)
            r.told = []
            r.stopping = true
            executor.run("\(chief(on: r.runHost, tab: r.remoteTabID)) stop", on: r.runHost)
            if let p = bg.proc, p.isRunning { p.terminate() }
            bg.proc = nil
            bg.run = nil
        }
        removePendingTurn(tabID: tid, originHost: originHost, lost: false)
        removePendingTurn(tabID: tid, originHost: originHost, lost: true)
        if !keepQueue { bg.queue = [] }
        bg.refused = []
        for i in bg.attached.indices { bg.attached[i].sent = false }
        bg.msgs = [Msg(.note, note)]
        saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: tid, on: originHost))
        bg.savedScroll = nil; ud.removeObject(forKey: tabScrollKey(for: tid, on: originHost))
        bg.focusSent = ""
        bg.context = 0; bg.window = 0; bg.unreadAnswer = false
        let removed = questions.contains { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == tid && sameHost(tabOrigin($0), originHost) }
        questions.removeAll { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == tid && sameHost(tabOrigin($0), originHost) }
        if removed { onQuestionsChanged() }
        resetAutoTitleIfNeeded(tid, on: originHost)
        sendNew(on: originHost, tab: tid, origin: originHost)
        tabsRev &+= 1
    }

    private func sendNew(on targetHost: String, tab: String? = nil, origin: String? = nil) {
        let tid = tab ?? activeTabID, org = origin ?? chatHost
        let key = clearingKey(tab: tid, runHost: targetHost)
        clearingByTab[key, default: 0] += 1
        executor.run("\(chief(on: targetHost, tab: tid)) new", on: targetHost) { [weak self] _ in
            guard let self else { return }
            let left = max(0, (self.clearingByTab[key] ?? 1) - 1)
            self.clearingByTab[key] = left == 0 ? nil : left
            guard left == 0 else { return }
            let queueBlockedOnClear: ([Queued], String, String) -> Bool = { items, tab, origin in
                items.contains { q in
                    let h = q.on ?? origin
                    let rt = sameHost(h, origin) ? tab : ChatTabInfo.mainID
                    return self.clearingKey(tab: rt, runHost: h) == key
                }
            }
            if !self.hasPendingApproval && (self.isActiveTab(tid, on: org) || queueBlockedOnClear(self.queue, self.activeTabID, self.chatHost)) {
                self.next(forTab: self.activeTabID, on: self.chatHost)
            }
            // Also wake any background tab whose queue held a turn behind this exact host/tab clear (skipping tabs holding a pending approval).
            for bg in Array(self.tabStates.values) where !bg.queue.isEmpty && !self.isActiveTab(bg.id, on: bg.hostKey) {
                if bg.msgs.contains(where: { self.isPendingApproval($0) }) { continue }
                let bgOrigin = self.session > 0 ? self.chatHost : bg.hostKey
                if (bg.id == tid && sameHost(bgOrigin, org)) || queueBlockedOnClear(bg.queue, bg.id, bgOrigin) {
                    self.next(forTab: bg.id, on: bgOrigin)
                }
            }
        }
    }

    func clear(keepQueue: Bool = false) {
        resetLocalState(keepQueue: keepQueue, clearAttached: false, note: "Context cleared. New conversation.")
        resetAutoTitleIfNeeded(activeTabID, on: chatHost)
        sendNew(on: chatHost, tab: activeTabID, origin: chatHost)
    }

    /// Startup host sync: updates which host Chief uses for the restored project without wiping its saved transcript.
    func syncChatHost(_ targetHost: String) {
        let oldHost = chatHost
        switchTabsHost(from: oldHost, to: targetHost, migrateLegacyMain: true)
        syncConnected()
    }

    /// Switching project in the project selector clears the chat context and starts a fresh chat on that project's host.
    func switchProject(to targetHost: String, label projectLabel: String) {
        let prevChatHost = chatHost
        let prevTab = activeTabID
        let note = switchProjectNote(project: projectLabel, host: targetHost)
        resetLocalState(keepQueue: false, clearAttached: true, note: note)  // stops any in-flight run (including cross-host) without wiping another host's Main
        if !sameHost(prevChatHost, targetHost) {
            switchTabsHost(from: prevChatHost, to: targetHost)
            resetLocalState(keepQueue: false, clearAttached: true, note: note)
        }
        syncConnected()
        var clearedKeys = Set<String>()
        let targets: [(runHost: String, tab: String, origin: String)] = [
            (prevChatHost, prevTab, prevChatHost),
            (targetHost, activeTabID, chatHost),
        ]
        for t in targets {
            let k = clearingKey(tab: t.tab, runHost: t.runHost)
            if clearedKeys.insert(k).inserted {
                sendNew(on: t.runHost, tab: t.tab, origin: t.origin)
            }
        }
    }

    func stop() {
        cancelPlans()
        guard let r = run, !r.stopping else { return }
        r.stopping = true
        r.status = "Stopping"; r.thinking = false
        executor.run("\(chief(on: r.runHost, tab: r.remoteTabID)) stop", on: r.runHost)
    }

    /// tellDone: a chat turn (all but Compact) takes the buttons pressed since the last one (acted) as chat.py's --done, kept
    /// out of the message so its reply header and the check-in/watch marker still lead it (decisions.heard, turn_kind).
    /// Pre-warm the SSH ControlMaster pool for Chief's host while the user starts speaking or typing.
    func prewarmChatMux() {
        let h = chatHost
        guard !isLocalHost(h) else { return }
        sshRpcMux?.warm(h)
    }

    private func start(_ r: Run, _ remote: String, tellDone: Bool = true, stdin: String, tab: String? = nil, origin: String? = nil) {
        r.tabID = tab ?? activeTabID
        r.originHost = origin ?? chatHost
        let active = isActiveTab(r.tabID, on: r.originHost)
        let bg = active ? nil : ensureTabState(r.tabID, on: r.originHost)
        if active { run = r } else { bg?.run = r }
        tabsRev &+= 1
        var remote = remote
        let doneList = active ? doneSince : (bg?.doneSince ?? [])
        if tellDone && !doneList.isEmpty {
            let bounded = Core.boundDone(doneList)
            r.told = bounded
            if active { doneSince = [] } else { bg?.doneSince = [] }
            remote += " --done " + shellQuote(bounded.joined(separator: "\n"))
        }
        r.model = model
        r.voiceVia = !r.spoken ? "typed" : (voice.isLive ? (voice.live.api.holdsCalls ? "live_gemini" : "live_openai") : "local_voice")
        if active {
            tps = 0; outTok = 0
            if !r.watch && !r.checkIn { voice.began(r) }
        } else {
            bg?.tps = 0; bg?.outTok = 0
        }
        log(.chief, name, .status, r.watch ? "watch: \(r.question)" : r.checkIn ? "check-in: \(r.question)" : "asked: \(r.question)")
        let p = executor.stream(remote, on: r.runHost, stdin: stdin, mux: true, onReplace: { [weak self] p in
            guard let self else { return }
            if self.isActiveTab(r.tabID, on: r.originHost) && self.run === r { self.proc = p }
            else if let state = self.tabStates[self.tabStateKey(r.tabID, on: r.originHost)], state.run === r { state.proc = p }
            else if p.isRunning { p.terminate() }
        }, onLine: { [weak self] l in self?.event(l, r) }, onFinish: { [weak self] result in
            guard let self, !r.gotDone else { return }
            self.lost(r, result.exitCode, stderrClass: Core.exitStderrClass(result.stderrTail, code: result.exitCode))
        })
        if active { proc = p } else { bg?.proc = p }
    }

    /// Resumes every turn saved when the app last quit mid-reply (both active and background tabs), restoring each into its owning tab.
    func resumeTurn() {
        func removeSource(legacyKey: String?, mapKey: String?, entryKey: String?) {
            if let lk = legacyKey {
                ud.removeObject(forKey: lk)
            } else if let mk = mapKey, let ek = entryKey, var map = ud.dictionary(forKey: mk) as? [String: [String: Any]] {
                map.removeValue(forKey: ek)
                if map.isEmpty { ud.removeObject(forKey: mk) } else { ud.set(map, forKey: mk) }
            }
        }
        var pending: [(rec: [String: Any], legacyKey: String?, mapKey: String?, entryKey: String?)] = []
        if run == nil, let key = [pendingKey, lostKey].first(where: { ud.dictionary(forKey: $0) != nil }),
           let p = ud.dictionary(forKey: key) {
            pending.append((p, key, nil, nil))
        }
        for mapKey in [pendingTurnsKey, lostTurnsKey] {
            if let map = ud.dictionary(forKey: mapKey) as? [String: [String: Any]] {
                for (ek, p) in map {
                    pending.append((p, nil, mapKey, ek))
                }
            }
        }
        for item in pending {
            let p = item.rec
            guard let id = p["id"] as? String, id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else {
                removeSource(legacyKey: item.legacyKey, mapKey: item.mapKey, entryKey: item.entryKey)
                continue
            }
            let tabID = (p["tab"] as? String).flatMap { ChatTabInfo.isValidID($0) ? $0 : nil } ?? ChatTabInfo.mainID
            let originHost = (p["origin"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? chatHost
            let runHost = (p["host"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? originHost
            let active = isActiveTab(tabID, on: originHost)
            let alreadyOwned = (active && run != nil) || (!active && tabStates[tabStateKey(tabID, on: originHost)]?.run != nil)
            if alreadyOwned {
                if let ek = item.entryKey, ek != tabStateKey(tabID, on: originHost) {
                    removeSource(legacyKey: item.legacyKey, mapKey: item.mapKey, entryKey: ek)
                }
                continue
            }
            let r = Run(p["question"] as? String ?? "The reply in progress", on: runHost)
            r.tabID = tabID; r.originHost = originHost
            if !sameHost(r.runHost, originHost) { r.meterStale = true }
            r.watch = p["watch"] as? Bool ?? false; r.checkIn = p["checkIn"] as? Bool ?? false
            r.turnId = id; r.model = model; r.resumed = true
            let usesLegacyDest = usesLegacyPendingSlot(tabID: tabID, originHost: originHost)
            let canonicalDestKey = tabStateKey(tabID, on: originHost)
            let samePendingSlot = (usesLegacyDest && item.legacyKey == pendingKey)
                || (!usesLegacyDest && item.mapKey == pendingTurnsKey && item.entryKey == canonicalDestKey)
            savePendingTurn(r, id)  // until its reply, as for any turn
            if !samePendingSlot {
                removeSource(legacyKey: item.legacyKey, mapKey: item.mapKey, entryKey: item.entryKey)
            }
            if active { run = r } else { ensureTabState(tabID, on: originHost).run = r }
            tabsRev &+= 1
            log(.chief, name, .status, "picking up the reply that was running when Greenlight quit")
            followTurn(r, id)
        }
    }

    /// `chat.py follow`: the turn's events from its first. The ones this Run already applied are skipped (the log only grows,
    /// and `send` streamed the same lines), so a refollow neither logs nor speaks anything twice.
    private func followTurn(_ r: Run, _ id: String) {
        r.seen = 0
        let p = executor.stream("\(chief(on: r.runHost, tab: r.remoteTabID)) follow \(shellQuote(id))", on: r.runHost, mux: true, onReplace: { [weak self] p in
            guard let self else { return }
            if self.isActiveTab(r.tabID, on: r.originHost) && self.run === r { self.proc = p }
            else if let bg = self.tabStates[self.tabStateKey(r.tabID, on: r.originHost)], bg.run === r { bg.proc = p }
            else if p.isRunning { p.terminate() }
        }, onLine: { [weak self] l in
            guard Core.turnLine(l) != nil else { return }  // counted as event() counts them
            r.seen += 1
            guard r.seen > r.applied else { return }
            r.refollows = 0  // something new: the connection works again
            self?.event(l, r)
        }, onFinish: { [weak self] result in
            guard let self, !r.gotDone, self.isOwningRun(r) else { return }
            if result.exitCode == 3 {  // pruned, or cleared from another window: nothing to wait for
                self.finish(r, ok: false, text: r.resumed ? "The reply that was running when Greenlight quit is gone." : "This reply is no longer on \(hostDisplayName(r.runHost)).")
                return
            }
            self.lost(r, result.exitCode, stderrClass: Core.exitStderrClass(result.stderrTail, code: result.exitCode))
        })
        if isActiveTab(r.tabID, on: r.originHost) && run === r { proc = p }
        else if let bg = tabStates[tabStateKey(r.tabID, on: r.originHost)], bg.run === r { bg.proc = p }
    }

    /// A whole JSON object, as `follow` writes every line: a piece cut off by a drop (ssh hands over its last bytes at exit) or
    /// a stray line isn't one, so it isn't counted, and a refollow sends the line whole.
    private static func turnLine(_ l: String) -> [String: Any]? {
        l.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
    }

    /// The connection ended before the reply (in the active or a background tab). Quitting: the turn goes on, and the next launch follows it. A dropped connection:
    /// the turn still runs on the host, so follow it again (five tries, backing off from refollowDelay: about a minute) before
    /// calling it lost; even then its id stays, so the next launch picks the reply up.
    private func lost(_ r: Run, _ code: Int32, stderrClass: String) {
        if Core.quitting || !isOwningRun(r) { return }
        if let id = r.turnId, !r.stopping, r.refollows < 5 {
            let wait = Core.refollowDelay * Double(1 << r.refollows)
            r.refollows += 1
            r.status = "Reconnecting to \(hostDisplayName(r.runHost))"
            DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in
                guard let self, self.isOwningRun(r), !r.gotDone else { return }
                self.followTurn(r, id)
            }
            return
        }
        if !r.stopping, let id = r.turnId { savePendingTurn(r, id, lost: true) }  // still running there: the next launch follows it
        finish(r, ok: false, text: r.stopping ? "Stopped." : Core.lostText(r.runHost, code, stderrClass: stderrClass))
    }

    /// Classifies a turn process's stderr for `lostText`. For exit 255 (SSH), scans newest-line-first with OpenSSH-specific
    /// phrases rather than `Diag.classify`'s broader HTTP/CLI telemetry regexes so hostnames like `login.example.com` or
    /// pre-auth banners don't disguise a network, timeout, or mux failure as an authentication error. A trailing proxy-close
    /// line (`Connection closed by UNKNOWN port 65535`, and any `kex_exchange_identification` close before it) falls back to
    /// `"network"` only when no other non-blank diagnostic sits above it; any classified cause above it wins, and an
    /// unclassified error above it returns `"other"` instead of blaming a lost connection.
    static func exitStderrClass(_ stderrTail: String, code: Int32) -> String {
        guard code == 255 else { return Diag.classify(stderrTail) }
        if stderrTail.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return "none" }
        let opts: String.CompareOptions = [.regularExpression, .caseInsensitive]
        let sshClasses: [(String, String)] = [
            ("ssh_mux", "mux_client_|muxclient:|muxserver_|ControlSocket\\b|Control socket connect\\(|ControlPath.*too long"),
            ("timeout", "\\btimed? +out\\b|\\btimeout,|not responding"),
            ("auth", "permission denied \\([^)]*\\)|permission denied, please try again|host key verification failed|remote host identification has changed|too many authentication failures|no more authentication methods to try|authentication failed"),
            ("network", "could not resolve|name or service not known|nodename nor servname|no such host|no route to host|connection (?:reset|refused|closed)|closed by remote|network is (?:unreachable|down)|network dropped connection|software caused connection abort|can(?:'t|not) assign requested address|host is unreachable|host is down|unexpected eof|broken pipe"),
        ]
        let proxyClose = "Connection closed by UNKNOWN port 65535"
        let kexClose = "kex_exchange_identification: Connection closed by remote host"
        var sawProxyClose = false, sawUnmatched = false
        for line in stderrTail.split(whereSeparator: \.isNewline).reversed() {
            if line.trimmingCharacters(in: .whitespaces).isEmpty { continue }
            if line.range(of: proxyClose, options: .caseInsensitive) != nil {
                sawProxyClose = true
                continue
            }
            if sawProxyClose, line.range(of: kexClose, options: .caseInsensitive) != nil {
                continue
            }
            for (cls, pattern) in sshClasses where line.range(of: pattern, options: opts) != nil {
                return cls
            }
            sawUnmatched = true
        }
        return (sawProxyClose && !sawUnmatched) ? "network" : "other"
    }

    /// Why a turn ended without its reply: a Mac with no greenlight to run, a full disk, a script traceback, or an ssh exit
    /// (255) classified by its stderr (mux, auth, timeout, network, or unexplained ssh failure) each get their own message.
    static func lostText(_ h: String, _ code: Int32, stderrClass: String = "none", server: String = host) -> String {
        let name = hostDisplayName(h)
        if code == misfit { return "This app and the Greenlight on \(name) are different versions. Help › Set Up Greenlight says which one to update." }
        if isLocalHost(h) && !isLocalHost(server) && (code == localBackendMissing || (code == 2 && !FileManager.default.fileExists(
            atPath: (hostPaths(for: h, defaultHost: server).code as NSString).expandingTildeInPath + "/scripts/chat.py"))) {
            return "Greenlight's scripts aren't on this Mac, and copying them from \(server) failed (exit \(code)). "
                + "Check that this Mac can ssh to \(server), or set localGreenlightCode to a greenlight checkout here."
        }
        if (1..<128).contains(code) {
            if stderrClass == "disk_full" {
                let who = isLocalHost(h) ? "This Mac" : name
                return "\(who)'s disk is full. Free some space and send again."
            }
            if stderrClass == "traceback" {
                return "Greenlight's script failed on \(name) (exit \(code))."
            }
        }
        if code == 255 {
            if isLocalHost(h) { return "Greenlight's script failed on \(name) (exit 255)." }
            switch stderrClass {
            case "network": return "Lost the connection to \(name) (exit 255)."
            case "timeout": return "Connection to \(name) timed out (exit 255)."
            case "ssh_mux": return "The shared SSH connection to \(name) failed (exit 255)."
            case "auth": return "SSH authentication to \(name) failed (exit 255)."
            default: return "SSH to \(name) failed (exit 255)."
            }
        }
        return "Lost the connection to \(name) (exit \(code))."
    }

    /// Chief asks for something on the user's screen (scripts/app_ui.py) and waits for the answer. The claim is on the host, so a
    /// reply followed again from its first event (a relaunch, a dropped connection) never does it twice.
    private func answerUI(_ id: String, _ r: Run) {
        let cmd = "\(pyCmd(on: r.runHost))/pane.py _ui", ex = executor
        ex.run("\(cmd) claim \(id)", on: r.runHost) { [weak self] res in
            guard res.exitCode == 0, let q = res.stdout.data(using: .utf8).flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) else { return }
            let answer: ([String: Any]) -> Void = { a in
                guard let d = try? JSONSerialization.data(withJSONObject: a) else { return }
                ex.run("\(cmd) reply \(id)", on: r.runHost, stdin: String(decoding: d, as: UTF8.self))
            }
            guard let self, self.isOwningRun(r), !r.stopping else { return answer(["ok": false, "error": "the user stopped this reply, so nothing was done"]) }
            let typing = r.carry.map { self.keyAt > $0.typed ?? .distantPast } ?? false  // as the reply's own [console: …]
            self.basementUI(ChiefAsk(q, id: id, looksOnly: r.watch || r.checkIn, stay: typing), answer)
        }
    }

    private func event(_ l: String, _ r: Run) {
        let active = isActiveTab(r.tabID, on: r.originHost) && run === r
        let bg = active ? nil : tabStates[tabStateKey(r.tabID, on: r.originHost)]
        guard (active || bg?.run === r), let j = Core.turnLine(l) else { return }
        if j["e"] as? String != "turn" { r.applied += 1 }  // the turn's own lines, as `follow` sends them again (seen)
        guard let e = j["e"] as? String else { return }
        if !isLocalHost(r.runHost) { serverConnected = true }
        syncConnected()
        switch e {
        case "turn":
            guard let id = j["id"] as? String else { break }
            if r.turnMs == nil { r.turnMs = Int(((ProcessInfo.processInfo.systemUptime - r.startUptime) * 1000).rounded()) }
            r.turnId = id
            savePendingTurn(r, id)
        case "ui":
            if let id = j["id"] as? String, id.range(of: #"^[0-9a-f]{32}\z"#, options: .regularExpression) != nil { answerUI(id, r) }
        case "fallback":
            let fromH = j["from"] as? String ?? ""
            let engine = j["engine"] as? String ?? "claude"
            let rawModel = j["model"] as? String
            let concrete = (rawModel != nil && rawModel != "default") ? rawModel : nil
            let fullModel = concrete.map { harnessOf($0) == engine ? $0 : "\(engine):\($0)" } ?? engine
            let shown = availableModels.first { $0.1 == fullModel || $0.1 == concrete }?.0
                ?? models.first { $0.1 == fullModel || $0.1 == concrete }?.0 ?? harnessDisplayName(engine)
            r.model = fullModel
            r.meterStale = true
            r.fellBack = true
            let why = (j["reason"] as? String) == "auth" || (j["reason"] as? String) == "missing" || (j["reason"] as? String) == "unavailable"
                ? "is unavailable" : "reached its usage limit"
            let note = "\(harnessDisplayName(fromH)) \(why); using \(shown)"
            if !r.stopping { r.status = note }
            log(.chief, name, .status, note)
        case "start":
            loadModels()
            let engine = j["engine"] as? String ?? "claude"
            let rawModel = j["model"] as? String
            let selected = (rawModel != nil && rawModel != "default") ? rawModel : engine
            let fallbackName = engine == "agy" ? "Antigravity" : engine.capitalized
            let shown = availableModels.first { $0.1 == selected || $0.1 == "\(engine):\(selected ?? "")" }?.0
                ?? models.first { $0.1 == selected }?.0 ?? fallbackName
            if r.fellBack {
                r.fellBack = false
            } else {
                r.status = "Starting \(shown)"
            }
            log(.chief, name, .status, "started on \(r.runHost): \(j["engine"] as? String ?? "claude") \(j["model"] as? String ?? "")")
        case "status":
            if !r.stopping {
                r.status = j["text"] as? String ?? r.status; r.thinking = j["thinking"] as? Bool ?? false
                if active { voice.status(byline(r, now: Date(), lead: true)) }
            }
            if let t = j["text"] as? String, t != r.steps.last?.title { log(.chief, name, .status, t) }  // a step's own title is its call line
        case "step":
            let s = Step(id: j["id"] as? String ?? UUID().uuidString, title: j["title"] as? String ?? "", detail: j["detail"] as? String ?? "")
            r.steps.append(s); r.call = j["call"] as? String ?? ""
            if !r.stopping {
                r.status = s.title; r.thinking = false
                if active { voice.status(byline(r, now: Date(), lead: true)) }
            }
            log(.chief, name, .call, r.call.isEmpty ? [s.title, s.detail].filter { !$0.isEmpty }.joined(separator: ": ") : r.call)
            if let input = j["input"] as? String, !r.call.contains(input) { log(.chief, name, .input, input) }  // the whole call, when the line cut it short
        case "step_done":
            if let i = r.steps.lastIndex(where: { $0.id == j["id"] as? String }) {  // the newest: a rerun's codex reuses item ids
                r.steps[i].ok = j["ok"] as? Bool ?? true
                r.steps[i].out = j["out"] as? String ?? ""
                r.steps[i].end = Date()
                r.steps[i].screens = (j["screens"] as? [[String: Any]])?.compactMap(AgentScreen.init)
                let out = j["full"] as? String ?? r.steps[i].out, ok = r.steps[i].ok == true
                log(.chief, name, ok ? .output : .failed, "\(ok ? "" : "failed · ")\(fmt(Date().timeIntervalSince(r.steps[i].start)))" + (out.isEmpty ? " · no output" : "\n" + out))
            }
        case "plan":
            let n = j["total"] as? Int ?? 0, k = j["done"] as? Int ?? 0, t = j["title"] as? String ?? ""
            r.plan = n > 0 ? Plan(done: k, total: n, title: t, eta: j["eta"] as? Double, at: Date()) : nil
            if active && !r.stopping { voice.status(byline(r, now: Date(), lead: true)) }
            if n > 0 { log(.chief, name, .status, "plan: \(k) of \(n) done" + (t.isEmpty ? "" : " · \(t)")) }
        case "approval_accepted": acceptApproval(r)
        case "approval":
            for i in j["items"] as? [[String: Any]] ?? [] {
                guard let id = i["id"] as? String, id.range(of: "^[0-9a-f]{12}$", options: .regularExpression) != nil else { continue }  // one chat.py made: it reaches a shell
                let kind = (i["kind"] as? String).flatMap { ["exec", "rule", "blocked"].contains($0) ? $0 : nil } ?? "rule"
                let always = (i["always"] as? [String] ?? []).filter { $0.hasPrefix("Bash(") && $0.hasSuffix(")") && $0.count <= 4000 }
                r.approvals.append(Approval(id: id, tool: i["tool"] as? String ?? "tool", what: i["what"] as? String ?? "", kind: kind,
                                            always: kind == "exec" && !always.isEmpty ? always : nil, engine: j["engine"] as? String ?? harnessOf(r.model)))
            }
            log(.chief, name, .status, "denied, waiting for your approval: " + r.approvals.map { "\($0.tool)(\($0.what))" }.joined(separator: ", "))
        case "think": log(.chief, name, .think, j["delta"] as? String ?? "")
        case "text_reset":
            r.open = r.open ?? staged(r.live).open; r.live = ""  // an [open: …] in a block the next one replaces still counts
            if active { voice.said = 0; voice.textReset() }
        case "text":  // a whole message (codex, opencode) shows but isn't spoken yet: it may be a progress note the reply restates;
            if r.firstTokenMs == nil { r.firstTokenMs = Int(((ProcessInfo.processInfo.systemUptime - r.startUptime) * 1000).rounded()) }
            r.live += j["delta"] as? String ?? ""; r.textAt = Date()  // finished() speaks the reply (from said = 0) at done
            if active && !r.watch && !r.checkIn && j["whole"] as? Bool != true { voice.live(r) }
        case "usage":
            if active {
                if let c = j["context"] as? Int, c > 0, !r.meterStale, c != context { context = c }
                if let t = j["tps"] as? Double {
                    if Int(t) != Int(tps) { tps = t }
                    if t > 0 { lastTps = t }
                }
                if let o = j["out"] as? Int, o != outTok { outTok = o }
            } else if let bg {
                if let c = j["context"] as? Int, c > 0, !r.meterStale { bg.context = c }
                if let t = j["tps"] as? Double { bg.tps = t; if t > 0 { bg.lastTps = t } }
                if let o = j["out"] as? Int { bg.outTok = o }
            }
        case "done":
            r.gotDone = true
            if !r.resumed && !r.watch && !r.checkIn {
                var lat: [String: Any] = [
                    "via": r.voiceVia,
                    "host_kind": isLocalHost(r.runHost) ? "local" : "remote",
                    "engine": harnessOf(r.model),
                    "result": (j["ok"] as? Bool ?? false) ? "ok" : "err",
                    "done_ms": Int(((ProcessInfo.processInfo.systemUptime - r.startUptime) * 1000).rounded()),
                ]
                if let v = r.turnMs { lat["turn_ms"] = v }
                if let v = r.firstTokenMs { lat["first_ms"] = v }
                if let v = r.firstTtsMs { lat["tts_ms"] = v }
                Diag.event("chief_lat", lat)
            }
            let ok = j["ok"] as? Bool ?? false, w = j["window"] as? Int ?? 0
            if active {
                if let c = j["context"] as? Int, c > 0, !r.meterStale { context = c }
                if w > 0 || ok, !r.meterStale { window = w }  // a good turn without a window (codex unread, opencode, pi): unknown, not the last harness's
            } else if let bg {
                if let c = j["context"] as? Int, c > 0, !r.meterStale { bg.context = c }
                if w > 0 || ok, !r.meterStale { bg.window = w }
            }
            var text = j["text"] as? String ?? ""
            if !ok, let note = staleBackendNote(model: r.model, error: text, host: r.runHost, code: hostPaths(for: r.runHost).code) { text = note }
            if r.question == "Compact context" {
                if ok, !r.meterStale, j["context"] as? Int == 0 {
                    if active { context = 0 } else { bg?.context = 0 }
                }
                let ctxNow = active ? context : (bg?.context ?? 0)
                if text.isEmpty { text = "Compacted. Context is now \(kfmt(ctxNow))." }
            }
            finish(r, ok: ok, text: r.stopping ? "Stopped." : text, questionStatus: j["question_status"] as? String,
                   questionID: j["question_id"] as? String,
                   supersededQuestionIDs: j["superseded_question_ids"] as? [String] ?? [])
        default: break
        }
    }

    private func restoreFailedFiles(_ r: Run, active: Bool, bg: ChatTabState?) {
        if r.spoken {  // hands-free, the next thing said would send them again (and fail again, if refused): say so, don't resend
            let note = "Not sent: \(r.files.map(\.name).joined(separator: ", ")). Drop them again to send them with what you say next."
            if active { fileSays(note) } else { bg?.fileNote = note }
            return
        }
        guard active || bg != nil else { return }
        var back = active ? files : (bg?.files ?? [])  // files added since stay; the failed send's join them as far as they fit
        for f in r.files where back.count < ChatFile.maxFiles
            && back.reduce(f.data.count, { $0 + $1.data.count }) <= ChatFile.maxTotal
            && !back.contains(where: { $0.id == f.id }) { back.append(f) }
        let out = r.files.filter { f in !back.contains { $0.id == f.id } }.map(\.name)
        let note = out.isEmpty
            ? "Your files are back above the field, to send again."
            : "Not sent and no room beside the files you added: \(out.joined(separator: ", ")). Attach them again to send them."
        if active {
            files = back
            if input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { input = r.text }  // and what was said about them
            fileSays(note)
        } else if let bg {
            bg.files = back
            if bg.input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                bg.input = r.text
                let dk = tabDraftKey(for: r.tabID, on: r.originHost)
                if !r.text.isEmpty { ud.set(r.text, forKey: dk) }
            }
            bg.fileNote = note
        }
    }

    func finish(_ r: Run, ok: Bool, text: String, questionStatus: String? = nil, questionID: String? = nil,
                supersededQuestionIDs: [String] = []) {
        let active = isActiveTab(r.tabID, on: r.originHost) && (run === r || run == nil)
        let bg = active ? nil : tabStates[tabStateKey(r.tabID, on: r.originHost)]
        removePendingTurn(tabID: r.tabID, originHost: r.originHost, lost: false)
        if let a = r.answering {  // a failed turn sends the question back, unless its host already recorded the answer (it stands there)
            let owner = a.owner ?? self
            if ok && !r.stopping { owner.answerLanded(a.q, a.text, "done") } else if a.recorded { owner.settleAnswer(a.q.id) } else { owner.answerBack(a.q, a.text, "failed", String(text.prefix(200))) }
        }
        if !ok {  // Chief may not have heard them: the next turn says them again
            if active { keepDone(r.told + doneSince) }
            else if let bg { bg.doneSince = Core.boundDone(r.told + bg.doneSince) }
            r.told = []
        }
        let tokens = active ? outTok : (bg?.outTok ?? 0)
        log(.chief, name, ok ? .status : .failed, (ok ? "replied in \(fmt(Date().timeIntervalSince(r.start)))" : "ended: \(text)")
            + (tokens > 0 ? " · ↓ \(kfmt(tokens)) tokens" : "") + (ok && r.watch && text.lowercased().hasPrefix("(nothing)") ? " · nothing to ask" : ""))
        if r.watch && (text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().hasPrefix("(nothing)") || !ok) {  // nothing to ask: no trace
            if active { run = nil; tps = 0 } else { bg?.run = nil; bg?.proc = nil; bg?.tps = 0 }
            tabsRev &+= 1
            let hasApp = active ? hasPendingApproval : (bg?.msgs.contains { isPendingApproval($0) } ?? false)
            if !hasApp { next(forTab: r.tabID, on: r.originHost) }  // after Clear: its own exit sends them; keep queued turns behind open approvals
            return
        }
        if !ok && !r.files.isEmpty {
            restoreFailedFiles(r, active: active, bg: bg)
        }
        var st = staged(text)
        if ok && !r.stopping { st.applyQuestionStatus(questionStatus) }
        let parts = st.parts, options = parts.options, count = ok && !r.stopping ? st.count : nil
        let body = st.body(count: count)  // the transcript: the gist, then any [screen] detail
        let gist = parts.detail == nil ? body : parts.gist.isEmpty ? count ?? "" : parts.gist
        let spoken = st.questionExpired ? [gist, Staged.expiredQuestionNotice].filter { !$0.isEmpty }.joined(separator: "\n\n") : gist
        if active {
            if !r.stopping && ok { voice.finished(st, spoken, detail: parts.detail) }
            else if !r.watch && !r.checkIn {  // a failure says the gist, never the detail
                voice.failed(parts.detail == nil ? body : parts.gist.isEmpty ? "It stopped. What it wrote is in the transcript." : parts.gist)
            }
        }
        let onChat = sameHost(r.runHost, r.originHost)
        let m = r.reply(body, ok: ok)
        m.options = options
        m.count = count
        m.questionExpired = st.questionExpired
        m.asksPlainly = ok && !r.stopping && questionStatus == "saved" && options.isEmpty
        if !onChat { m.host = r.runHost }
        m.approvals = r.stopping ? [] : r.approvals
        if !m.approvals.isEmpty {
            if !m.approvals.contains(where: \.runnable) { m.decided = "blocked" }  // nothing to approve: it doesn't hold the queue
            else { m.approvalsAt = Date(); approvalsRev &+= 1 }
        }
        if ok { acceptApproval(r) }  // older backends only signal acceptance through a successful turn
        if r.pendingApproval == nil {
            if active { expireApprovals(as: "expired_replaced", save: false, only: { sameHost($0.host ?? r.originHost, r.runHost) }) }
            else if let bg { expireApprovalsIn(bg, tabID: r.tabID, originHost: r.originHost, as: "expired_replaced", save: false, only: { sameHost($0.host ?? r.originHost, r.runHost) }) }
        }
        if active, drawsCanvas(r, ok: ok, voiceOn: voice.on), let call = canvasCall(st) { canvas.draw(call.f, call.arg); m.canvas = true }  // a typed reply's canvas (#208); voice mode has its stage
        if active {
            msgs.append(m)
        } else if let bg {
            bg.msgs.append(m)
        }
        var chatQ: Question?
        var suppressedRepeat = st.questionAlreadyAnswered
        let chatVisible = active && popoverShown()
        let turnKind = r.checkIn ? "check-in" : r.watch ? "watch" : "chat"
        if ok && !options.isEmpty {
            var q = Question(text: body, options: options, ping: false)
            q.host = r.runHost  // retain the asking host when this window later switches projects
            q.originHost = r.originHost
            q.tabID = r.tabID
            q.rows = st.hexes.map { resolveHexes($0, pucks, scope: onChat ? scope() : nil) }
            q.decisionID = questionID
            if r.checkIn || r.watch { q.delivery = r.delivery }
            q.kind = turnKind
            if chatVisible || r.stopping || r.checkIn { q.deferredToRound = true }  // no banner posted (chat already open, or an idle suggestion): never light menu bar needs-you (#650)
            let supersededSet = Set(supersededQuestionIDs)
            let answeredMidTurn = questions.contains {
                !$0.ping && $0.id != r.answering?.q.id && $0.answer != nil && $0.answer != "(superseded)" && $0.answer != "(dismissed)"
                    && ($0.answeredAt ?? .distantPast) >= r.start
                    && sameHost(askedOn($0), r.runHost)
                    && ($0.tabID ?? ChatTabInfo.mainID) == r.tabID
                    && Self.sameExactChatQuestion($0, q)
            }
            if answeredMidTurn {
                m.options = []
                suppressedRepeat = true
            } else {
                // Replacement question is open (e.g. relabelled options): close any in-flight queued answers to its superseded copies so answerBack never reopens an obsolete card beside it.
                if !supersededSet.isEmpty {
                    closeSending(where: { !$0.ping && sameHost(askedOn($0), r.runHost) && ($0.tabID ?? ChatTabInfo.mainID) == r.tabID && $0.decisionID.map { supersededSet.contains($0) } == true }, as: "(superseded)")
                }
                _ = supersedeChatDuplicates(matching: q, on: r.runHost, supersededIDs: supersededSet)
                questions.append(q); chatQ = q
                onQuestionsChanged()
            }
        }
        if !active, let bg {
            saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: r.tabID, on: r.originHost))
        }
        if active && ok && !r.stopping && (!parts.shown.isEmpty || count != nil) {  // light up the hexes it's about, until the next reply (cleared now, so a failed call can't leave old ones lit)
            picks += 1
            let n = picks
            light([], false)
            let window = onChat ? scope() : nil  // the scope this turn's Chief had: its window's workspaces first
            if let h = st.hexes { light(resolveHexes(h, pucks, scope: window), true) }  // Chief said which: no guessing
            else { pickHexes(body, dwimScopedPucks(pucks, window), asked: asksToShow(r.question)) { [weak self] names, open in if n == self?.picks { self?.light(names, open) } } }
        }
        if active {
            run = nil; tps = 0
        } else if let bg {
            bg.run = nil; bg.proc = nil; bg.tps = 0
            if !r.watch && !r.checkIn { bg.unreadAnswer = true }
        }
        tabsRev &+= 1
        if active && ok && !r.stopping && !r.watch && !r.checkIn {
            if let w = st.console {
                let up = w == centerMark  // up leaves a draft where it is, so only keys since hold it
                if let c = r.carry, keyAt > c.typed ?? .distantPast || (c.moved == "done" && !up) {
                    msgs.append(Msg(.note, "Next: \(up ? "the Center view" : w), not opened: you may still be typing in \(c.name)'s terminal."))
                } else { openConsole(w) }
                if !r.superseded { point(w, on: r.runHost) }
            }
            if let u = st.open ?? r.open { browse(u) }  // the reply's own [open: URL], else one from a block before it
        }
        let doReset = ok && st.reset && onChat
        if doReset {  // [chat: reset]: after this reply, which says so; what's queued goes to the new conversation, once it's clear
            let tid = r.tabID, org = r.originHost, epoch = chatEpoch
            let key = clearingKey(tab: tid, runHost: org)
            clearingByTab[key, default: 0] += 1  // now, so nothing sent before the clear goes to the old conversation
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                let left = max(0, (self.clearingByTab[key] ?? 1) - 1)
                self.clearingByTab[key] = left == 0 ? nil : left
                if self.chatEpoch == epoch {
                    if self.isActiveTab(tid, on: org) { self.clear(keepQueue: true) }
                    else { self.clearBackgroundTab(tid, on: org, keepQueue: true, note: "Context cleared. New conversation.") }
                } else if left == 0 {
                    self.next(forTab: tid, on: org)
                }
            }
        }
        if !chatVisible && !r.stopping {
            let said = st.questionExpired ? Staged.expiredQuestionNotice :
                [spoken, parts.detail ?? ""].filter { !$0.isEmpty }.joined(separator: "\n\n")
            let notifyWs = chatQ?.targetWorkspaces ?? st.hexes.map { resolveHexes($0, pucks, scope: onChat ? scope() : nil) }
            if r.delivery != "board" && inOwnScope(workspaces: notifyWs, pingHost: r.runHost) { missed += 1 }
            let approve = m.approvals.contains(where: \.runnable)
            let title = approve ? "Needs your approval: \(r.question.prefix(60))" : ok ? "\(name) asks: \(r.question.prefix(60))" : "Didn't finish: \(r.question.prefix(60))"
            let allowReply = !st.questionExpired && !suppressedRepeat
            // A finished reply, an idle suggestion or a background check is silent: Center has it. An approval, or a turn you started that
            // can't go on without you, still notifies: attention.py weighs greenlight's own questions, not a chat's.
            if approve || (!r.checkIn && !r.watch && (chatQ != nil || !ok || (m.asksPlainly && allowReply))) {
                notify(title: title, body: String(said.prefix(240)), subtitle: fmt(m.duration),
                       reply: allowReply, id: chatQ.map { bannerKey(for: $0) }, questionID: chatQ?.id, freeform: allowReply, delivery: r.delivery,
                       pingKind: turnKind, ts: chatQ?.ts ?? Date(),
                       workspaces: notifyWs, pingHost: r.runHost)
            }
        }
        let hasApp = active ? hasPendingApproval : (bg?.msgs.contains { isPendingApproval($0) } ?? false)
        if !doReset && !hasApp { next(forTab: r.tabID, on: r.originHost) }  // a reset sends it once clear; pending approvals wait for a decision
    }

    // MARK: pings

    /// Outbox lines already shown, one count per host's outbox, so pings sent while the Mac slept still arrive. -1: never read,
    /// so the first tail starts at the end instead of replaying old pings. Keyed by host name, so changing `host` keeps each
    /// file's count; the single "seen" from before was `host`'s.
    func seen(_ h: String = host) -> Int {
        ud.object(forKey: "seen-\(hostNorm(h))") as? Int ?? (sameHost(h, host) ? ud.object(forKey: "seen") as? Int : nil) ?? -1
    }
    func setSeen(_ n: Int, _ h: String = host) {
        ud.set(n, forKey: "seen-\(hostNorm(h))")
        if sameHost(h, host) { ud.removeObject(forKey: "seen") }  // migrated: another host made `host` later starts at its own end
    }

    var outboxProc: Process?, localOutboxProc: Process?
    private var outboxGen = 0, localOutboxGen = 0
    private var remoteOutbox: (host: String, home: String?, launchedAt: Date, exited: Bool)?
    /// Terminates active outbox tail processes (and their process groups) and invalidates pending reconnect timers.
    func stopOutbox() {
        outboxGen &+= 1
        localOutboxGen &+= 1
        remoteOutbox = nil
        terminateProcessGroup(outboxProc); outboxProc = nil
        terminateProcessGroup(localOutboxProc); localOutboxProc = nil
    }
    /// Restarts a remote outbox tail immediately on wake or network roam, bypassing the 15 s error backoff
    /// and terminating any wedged pre-sleep/pre-roam SSH socket. `minAge` coalesces back-to-back wake notifications.
    @discardableResult
    func restartRemoteOutbox(minAge: TimeInterval = 0) -> Bool {
        guard !Core.quitting, let target = remoteOutbox else { return false }
        let now = Self.outboxNow()
        let activeProc = sameHost(target.host, host) ? outboxProc : localOutboxProc
        if minAge > 0, !target.exited, activeProc?.isRunning == true {
            let age = now.timeIntervalSince(target.launchedAt)
            if age >= 0, age < minAge { return false }
        }
        tailOutbox(on: target.host, home: target.home)
        // A wake or network recovery gives a down/expired host one grace window to reconnect and replay resolves.
        let k = hostNorm(target.host), cutoff = now.addingTimeInterval(Self.outboxGrace - Self.outboxGiveUp)
        outboxDown[k] = max(outboxDown[k] ?? outboxSince, cutoff)
        return true
    }
    /// Tails `h`'s outbox.jsonl: the configured host's, and (macSide) this Mac's too, whose scan asks about its own workspaces.
    /// `exec`: bash would keep tail as a child, and ending the shell (a quit) left it running until the next line.
    /// Fewer lines there than were seen: another file (the host was rebuilt), read from its start, or from after the last line
    /// taken when that's in it (tail -F had moved on to the new file). One that's there but can't be read ends this, to try
    /// again: tail would print all of it once it could.
    /// awk, not wc: a last line without its newline (a killed append) counts, as it does here once the connection drops.
    /// The backlog's end in #start is wc's: that line only comes with its newline.
    func tailOutbox(on h: String = host, home: String? = nil) {
        guard !Core.quitting else { return }
        let n = seen(h), main = sameHost(h, host)
        if main {
            outboxGen &+= 1
            terminateProcessGroup(outboxProc); outboxProc = nil
        } else {
            localOutboxGen &+= 1
            terminateProcessGroup(localOutboxProc); localOutboxProc = nil
        }
        if !isLocalHost(h) { remoteOutbox = (host: h, home: home, launchedAt: Self.outboxNow(), exited: false) }
        // Replacing an active tail suppresses its old onFinish (gen bumped), so clear pre-restart caught-up/replayed state now.
        let k = hostNorm(h)
        if outboxStarted[k] != nil { outboxExited(h) }
        outboxEnd[k] = nil
        let gen = main ? outboxGen : localOutboxGen
        let dir = home ?? hostPaths(for: h).home
        var prev: String?  // the line before, from #start on
        let tail = [
            "f=\(shellPath(dir))/outbox.jsonl; IFS= read -r last; touch \"$f\" 2>/dev/null; n=\(n < 0 ? "" : String(n)); t=0",
            // a folder above it that's there but shut would pass for no file
            #"d=$(dirname "$f"); while [ ! -d "$d" ]; do d=$(dirname "$d"); done; [ -x "$d" ] || exit 1"#,
            #"if [ -e "$f" ]; then [ -r "$f" ] && t=$(LC_ALL=C awk 'END{print NR}' "$f" 2>/dev/null) && [ -n "$t" ] || exit 1; fi; n=${n:-$t}"#,
            #"if [ "$n" -gt "$t" ]; then n=; [ -z "$last" ] || n=$(LC_ALL=C grep -nxF -e "$last" "$f" 2>/dev/null | tail -n 1 | cut -d: -f1 | grep -x '[0-9]*'); n=${n:-0}; fi"#,
            ##"c=$(wc -l 2>/dev/null < "$f" | tr -d ' '); echo "#start $n ${c:-0}"; exec tail -n +$((n+1)) -F "$f" 2>/dev/null"##,
        ].joined(separator: "; ")
        let p = executor.stream(tail,
            on: h, stdin: (ud.string(forKey: Self.lastLineKey(h)) ?? "") + "\n", mux: false,
            onLine: { [weak self] l in
                guard let self, (main ? self.outboxGen : self.localOutboxGen) == gen else { return }
                guard prev != nil || l.hasPrefix("#start ") else { return }  // what a startup file printed when the command never ran
                // counted past the last full line: the first thing in is the newline a killed append lacked
                let owed = l.isEmpty && prev?.hasPrefix("#start ") == true && self.seen(h) > self.outboxEnd[hostNorm(h)] ?? 0
                prev = l
                if !owed { self.ping(l, from: h) }
            },
            onFinish: { [weak self] _ in  // network drop, sleep, host reboot: reconnect
                guard let self, !Core.quitting, (main ? self.outboxGen : self.localOutboxGen) == gen else { return }
                if !isLocalHost(h), self.remoteOutbox?.host == h { self.remoteOutbox?.exited = true }
                self.outboxExited(h)
                if main { self.serverConnected = false; self.syncConnected() }
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in
                    guard let self, !Core.quitting, (main ? self.outboxGen : self.localOutboxGen) == gen else { return }
                    self.tailOutbox(on: h, home: home)
                }
            })
        if main { outboxProc = p } else { localOutboxProc = p }
    }
    static func lastLineKey(_ h: String) -> String { "outbox-last-\(hostNorm(h))" }

    func ping(_ l: String, from h: String = host) {
        if l.hasPrefix("#start ") {
            let nums = l.dropFirst(7).split(separator: " ").compactMap { Int($0) }  // "#start <from> <lines then>"
            setSeen(nums.first ?? 0, h)
            outboxEnd[hostNorm(h)] = nums.count > 1 ? nums[1] : nums.first ?? 0  // the backlog it replays ends there
            outboxStarted[hostNorm(h)] = Self.outboxNow()
            if sameHost(h, host) { serverConnected = true; syncConnected(); onHostBack() }
            reconcileSending(on: h)  // an answer the last run quit while sending
            syncAway(with: h)
            if outboxProc != nil || localOutboxProc != nil { syncTabs(with: h) }
            return
        }
        setSeen(seen(h) + 1, h)
        if !l.isEmpty { ud.set(l, forKey: Self.lastLineKey(h)) }  // where a replaced outbox was read to (tailOutbox)
        guard let d = l.data(using: .utf8), let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return }
        if j["away"] != nil {  // away hours changed on your phone, or on another Mac
            struct Line: Decodable { let away: SharedAway }
            if let l = try? JSONDecoder().decode(Line.self, from: d) { meetAway(l.away, from: h) }
            return
        }
        if j["chat_tabs"] != nil || j["chat_tab_select"] != nil {  // chat tabs changed on your phone, another Mac, or by Chief
            struct Line: Decodable { let chat_tabs: [ChatTabInfo]?; let chat_tabs_rev: Int?; let chat_tab_select: ChatTabSelect? }
            if let l = try? JSONDecoder().decode(Line.self, from: d) {
                if let list = l.chat_tabs { meetTabs(list, rev: l.chat_tabs_rev ?? 0, from: h) }
                if let sel = l.chat_tab_select { meetTabSelection(sel, from: h) }
            }
            return
        }
        let mine = { (q: Question) in q.ping && sameHost(self.askedOn(q), h) }  // a line only touches the pings its own host sent
        if let k = j["resolve"] as? String {  // greenlight noticed the question no longer applies: close it quietly
            let why = j["why"] as? String ?? "no longer needed"
            let resolvedBid = (sameHost(h, host) ? "" : hostNorm(h) + ":") + k
            let ts = (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()
            closeSending(where: { $0.key == k && mine($0) }, as: "(resolved: \(why))")
            unmarkEarlierSends { $0.key == k && mine($0) }
            if retireOpenQuestions(where: { $0.key == k && mine($0) }, as: "(resolved: \(why))", settleDeskAt: ts, extraRetract: [resolvedBid]) {
                onQuestionsChanged()
            }
            return
        }
        if let rid = j["resolve_record"] as? String {  // answered, dismissed, superseded, or resolved on the host
            let why = (j["reason"] as? String) ?? "stale"
            let answered = j["answered"] as? String
            let dismissed = j["dismissed"] as? Bool ?? false
            let superseded = j["superseded"] as? Bool ?? false
            let ts = (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()
            retireRecord(rid, on: h, answer: answered, reason: why, dismissed: dismissed, superseded: superseded, ts: ts)
            onResolveRecord(rid, h, answered, why, dismissed, superseded, ts)
            return
        }
        if let rid = j["interrupt"] as? String {  // its host says this open question can't wait: the one thing that notifies
            guard let why = Interrupt(why: j["why"] as? String, stuck: (j["stuck"] as? NSNumber)?.intValue ?? 0) else { return }
            guard let i = questions.lastIndex(where: { mine($0) && $0.record == rid && ($0.answer == nil || $0.sending != nil) }) else { return }
            questions[i].interrupt = why  // one whose answer is on its way keeps it, in case that answer fails and it reopens
            questions[i].deferredToRound = nil
            if questions[i].answer == nil { notify(for: questions[i]) }
            return
        }
        if let oldKey = j["reopen"] as? String {  // situation dedupe reopened an auto-resolved ping quietly (no new banner), or a revoked phone's answer was undone
            let newKey = (j["key"] as? String) ?? (oldKey.isEmpty ? nil : oldKey)
            let recId = j["record"] as? String
            let revoked = j["revoked"] as? Bool ?? false
            let ts = (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()
            let matchesKeyOrRec: (Question) -> Bool = { q in
                (recId != nil && q.record == recId) || (!oldKey.isEmpty && q.key == oldKey) || (newKey != nil && q.key == newKey)
            }
            let revivable: (Question) -> Bool = { q in
                mine(q) && (revoked ? (recId != nil && q.record == recId && q.answer != nil)
                                    : ((q.answer?.hasPrefix("(resolved:") == true) && matchesKeyOrRec(q)))
            }
            if let i = questions.lastIndex(where: revivable) {
                var q = questions[i]
                q.answer = nil
                q.answeredAt = nil
                q.sending = nil
                q.key = newKey
                q.ts = ts
                if let r = recId { q.record = r }
                if let d = j["delivery"] as? String { q.delivery = normalizeDelivery(d) }  // today's policy for its kind (#636)
                if let pk = j["ping_kind"] as? String { q.kind = Self.normalizePingKind(pk, key: newKey) }
                q.deadline = Self.parseDeadline(j["deadline"])
                q.deferredToRound = true  // quiet reopen posts no banner: waits in Decision Queue / next round (#650)
                q.interrupt = nil  // its host starts over too, and says so again if work is still stuck
                q.bannerReason = nil
                q.bannerShortReason = nil
                if q.ws?.isEmpty ?? true, let w = (j["ws"] as? [String])?.filter({ !$0.isEmpty }), !w.isEmpty {
                    q.ws = w  // a board ping lives on its cards; never move one that already names its own
                }
                questions[i] = q
                onQuestionsChanged()
            } else if let text = j["question"] as? String, !text.isEmpty,
                      !questions.contains(where: { mine($0) && $0.answer == nil && matchesKeyOrRec($0) }) {
                let ws = (j["ws"] as? [String])?.filter { !$0.isEmpty }
                var q = Question(text: text, options: j["options"] as? [String] ?? [], ping: true, ts: ts, key: newKey,
                                 ws: ws?.isEmpty == false ? ws : nil, delivery: normalizeDelivery(j["delivery"] as? String),
                                 kind: Self.normalizePingKind(j["ping_kind"] as? String, key: newKey))
                q.record = recId
                q.deadline = Self.parseDeadline(j["deadline"])
                q.host = h
                q.deferredToRound = true  // quiet reopen posts no banner (#650)
                questions.append(q)
                onQuestionsChanged()
            }
            return
        }
        guard let raw = j["text"] as? String else { return }
        let (text, options) = splitOptions(raw)  // pings live in the bell inbox + banner only, not the chat
        let key = j["key"] as? String
        let recId = j["record"] as? String
        let pk = Self.normalizePingKind(j["ping_kind"] as? String, key: key)
        let ws = (j["ws"] as? [String])?.filter { !$0.isEmpty }
        let delivery = normalizeDelivery(j["delivery"] as? String)
        let deadline = Self.parseDeadline(j["deadline"])
        let auto = j["auto"] as? [String: Any], aid = auto?["id"] as? String, chose = auto?["choice"] as? String
        let exempt = (j["kind"] as? String).map { alwaysInterruptSet.contains(Self.normalizePingKind($0)) } == true  // a custom kind's ping_kind is "custom"
        if aid == nil, let i = questions.firstIndex(where: { mine($0) && $0.answer == nil && $0.text == text && $0.options == options && $0.key == key && normalizeDelivery($0.delivery) == delivery }) {
            let nextWs = ws?.isEmpty == false ? ws : nil
            let kindChanged = questions[i].kind != pk
            let exemptChanged = (questions[i].budgetExempt == true) != exempt
            let wsChanged = questions[i].ws != nextWs
            if let r = recId, questions[i].record != r { questions[i].record = r }  // asked again under a new record (its head moved): answer that one
            if wsChanged { questions[i].ws = nextWs }
            if questions[i].deadline != deadline { questions[i].deadline = deadline }
            if kindChanged || exemptChanged {
                questions[i].kind = pk; questions[i].budgetExempt = exempt ? true : nil
            }
            if kindChanged || exemptChanged || wsChanged {  // re-classified or moved projects: drop cached banner so flushAwayHeld rebuilds from the question
                heldBanners.removeAll { $0.questionID == questions[i].id }
            }
            if kindChanged || deadline != nil {  // another kind of question, or has a deadline: its host weighs it afresh
                let hadMark = questions[i].interrupt != nil
                if hadMark {
                    let stale = bannerIDs(for: questions[i])
                    questions[i].interrupt = nil
                    questions[i].awayHeldAt = nil
                    questions[i].bannerReason = nil
                    retractBanners(stale)
                }
                if kindChanged || hadMark {
                    questions[i].bannerShortReason = delivery == "banner" ? pingKindPhrase(pk) : nil
                }
            }
            let told = questions[i].interrupt != nil  // its host interrupted you for it: the repeat's banner is already up, or held
            logNotify(pingKind: pk, shown: false, why: bannerSuppression(pk, delivery: delivery, away: told, workspaces: questions[i].targetWorkspaces, pingHost: askedOn(questions[i])) ?? (told ? "replaced" : "silent"), reply: session == 0)  // a desk/board/quiet/project/away repeat never had a banner to replace
            return
        }
        let sameOpen: (Question) -> Bool = { q in
            mine(q) && ((recId != nil && q.record == recId) || (key != nil && q.key == key) || (key == nil && q.key == nil && q.text == text))
        }
        var fresh = true  // a newer ping about the same workspace replaces the open one
        var supersededBanners = [String]()
        var interrupted: Question?  // the one it replaces had interrupted you
        closeSending(where: sameOpen, as: "(superseded)")
        unmarkEarlierSends(where: sameOpen)
        for i in questions.indices where questions[i].answer == nil && sameOpen(questions[i]) {
            if questions[i].interrupt != nil && questions[i].kind == pk && deadline == nil { interrupted = questions[i] }  // another kind of question: its host weighs it afresh
            questions[i].answer = "(superseded)"
            questions[i].awayHeldAt = nil
            heldBanners.removeAll { $0.questionID == questions[i].id }
            supersededBanners.append(contentsOf: bannerIDs(for: questions[i]))
            if replyingTo == questions[i].id { replyingTo = nil; replyText = "" }
            fresh = false
        }
        let nid = (sameHost(h, host) ? "" : hostNorm(h) + ":") + (key ?? "question:\(text)")  // one banner per host's key
        let staleSuperseded = interrupted != nil && aid == nil ? supersededBanners.filter { $0 != nid } : supersededBanners  // nid: retaken below
        if !staleSuperseded.isEmpty { retractBanners(staleSuperseded) }
        var q = Question(text: text, options: options, ping: true, ts: (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date(), key: key,
                         ws: ws?.isEmpty == false ? ws : nil, delivery: delivery, kind: pk)
        q.record = recId
        q.deadline = deadline
        q.host = h  // the reply goes to the host that asked; a ping saved before this field answers on `host` (answer())
        let qWs = q.targetWorkspaces, qHost = askedOn(q)
        let silent = { self.logNotify(pingKind: pk, shown: false, why: self.bannerSuppression(pk, delivery: delivery, away: false, workspaces: qWs, pingHost: qHost) ?? "silent",
                                      reply: self.session == 0) }
        if let aid, let chose {  // answered for you (auto tier 1, or a deadline default at the round): in Answered
            let isDeadline = (auto?["via"] as? String) == "deadline"
            q.answer = isDeadline ? "Deadline: \(chose)" : "Auto: \(chose)"; q.auto = aid
            questions.append(q)
            return silent()  // news: it sits in Answered, with its Undo
        }
        if let s = j["suggest"] as? [String: Any], let ch = s["choice"] as? String, options.contains(ch) {
            q.suggest = Suggest(choice: ch, prob: (s["prob"] as? NSNumber)?.doubleValue ?? 0, count: (s["count"] as? NSNumber)?.intValue ?? 0,
                                agree: (s["agree"] as? NSNumber)?.intValue ?? 0)
        }
        if exempt { q.budgetExempt = true }  // kept for a banner rebuilt after a restart (flushAwayHeld), which only has `kind` (pk)
        if let interrupted {  // its host won't say it twice
            q.interrupt = interrupted.interrupt; q.bannerReason = q.interrupt?.reason.banner; q.bannerShortReason = q.interrupt?.reason.short
        } else if delivery == "banner" { q.bannerShortReason = pingKindPhrase(pk) }
        questions.append(q)
        if !popoverShown() && fresh && q.inQueue {
            if allowsBanner(workspaces: qWs, pingHost: qHost) { unread += 1 }
            if inOwnScope(workspaces: qWs, pingHost: qHost) { missed += 1 }
        }
        // No reason to interrupt came with it: it waits in silence, marked in the menu bar and the queue. One that already had a reason
        // quietly takes its old notification's place, or its place among those away hours hold.
        if let interrupted { notify(for: q, passive: interrupted.awayHeldAt == nil) } else { silent() }
    }

    /// The notification of a question its host interrupted you for: `notify` words it from `q.interrupt`.
    private func notify(for q: Question, passive: Bool = false) {
        notify(title: name, body: q.text, subtitle: nil, id: bannerKey(for: q), questionID: q.id, pingKind: q.kind ?? "other", ts: q.ts,
               passive: passive, workspaces: q.targetWorkspaces, pingHost: askedOn(q))
    }

    static func parseDeadline(_ raw: Any?) -> Deadline? {
        guard let d = raw as? [String: Any],
              let rawAt = d["at"], !(rawAt is Bool),
              let at = (rawAt as? NSNumber)?.doubleValue, at.isFinite, at > 0,
              let label = d["label"] as? String, !label.isEmpty,
              let choice = d["choice"] as? String, !choice.isEmpty else { return nil }
        return Deadline(at: at, label: label, choice: choice)
    }

    static let notifyWhyTokens: Set<String> = TelemetryGen.notifyWhyTokens
    static let pingOpenViaTokens: Set<String> = TelemetryGen.pingOpenViaTokens
    static var suppressNotifyDiag: Bool { (devDir != nil || (selftest && !unittest)) && !uitest }

    /// A ping kind token safe for Diag (lowercase enum-like token, never free text, long IDs or workspace names).
    static func normalizePingKind(_ raw: String?, key: String? = nil) -> String {
        if let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           s.range(of: #"^[a-z0-9][a-z0-9_.:+-]{0,47}$"#, options: .regularExpression) != nil,
           !TelemetryGen.isLong(s) {
            return s
        }
        if let k = key, k.hasPrefix("@") {
            let head = String(k.dropFirst()).split(maxSplits: 1, whereSeparator: { $0 == ":" || $0 == "!" }).first.map(String.init) ?? ""
            let slug = head.lowercased()
                .replacingOccurrences(of: #"[^a-z0-9]+"#, with: "-", options: .regularExpression)
                .trimmingCharacters(in: CharacterSet(charactersIn: "-"))
                .replacingOccurrences(of: #"(-[\d.]+[a-z]?)+$"#, with: "", options: .regularExpression)
            if !slug.isEmpty, slug.count <= 48, !TelemetryGen.isLong(slug) { return slug }
        }
        return "other"
    }

    private var activeBannerIDs = Set<String>()
    private var paneBannerIDs = [String: Set<String>]()
    private var chatBannerIDs = Set<String>()
    private var roundBannerIDs = Set<String>()
    private var questionBannerIDs = [UUID: Set<String>]()
    var retractedBannerIDs = [String]()  // --uitest / --unittest inspection of retracted Notification Center banners

    private func trackBannerID(_ bid: String, questionID: UUID?, freeform: Bool, openChat: Bool, pane: [String: Any]?) {
        if let questionID { questionBannerIDs[questionID, default: []].insert(bid) }
        if freeform || openChat || bid.hasPrefix("brief:") { chatBannerIDs.insert(bid) }
        if bid.hasPrefix("round:") { roundBannerIDs.insert(bid) }
        if let pane {
            if let wid = pane["wid"] as? Int, let p = pane["pane"] as? Int {
                paneBannerIDs["pane:\(wid):\(p)", default: []].insert(bid)
            }
            if let pws = pane["ws"] as? String, !pws.isEmpty {
                paneBannerIDs["ws:\(pws)", default: []].insert(bid)
            }
        }
    }

    private func untrackBannerIDs(_ idSet: Set<String>) {
        activeBannerIDs.subtract(idSet)
        chatBannerIDs.subtract(idSet)
        roundBannerIDs.subtract(idSet)
        for k in Array(paneBannerIDs.keys) {
            paneBannerIDs[k]?.subtract(idSet)
            if paneBannerIDs[k]?.isEmpty == true { paneBannerIDs.removeValue(forKey: k) }
        }
        for qid in Array(questionBannerIDs.keys) {
            questionBannerIDs[qid]?.subtract(idSet)
            if questionBannerIDs[qid]?.isEmpty == true { questionBannerIDs.removeValue(forKey: qid) }
        }
    }

    private func bannerIDs(for q: Question) -> [String] {
        var ids = [bannerKey(for: q)]
        if let extra = questionBannerIDs[q.id] { ids.append(contentsOf: extra) }
        return ids
    }

    /// Retracts delivered and pending macOS Notification Center banners and clears local tracking state.
    func retractBanners(_ ids: [String]) {
        let unique = Array(Set(ids.filter { !$0.isEmpty }))
        guard !unique.isEmpty else { return }
        let idSet = Set(unique)
        untrackBannerIDs(idSet)
        heldBanners.removeAll { idSet.contains($0.id) }
        if uitest || unittest { retractedBannerIDs.append(contentsOf: unique) }
        guard !selftest && !uitest && !unittest else { return }
        let un = UNUserNotificationCenter.current()
        un.removeDeliveredNotifications(withIdentifiers: unique)
        un.removePendingNotificationRequests(withIdentifiers: unique)
    }

    func retractChatBanners() {
        let ids = Array(chatBannerIDs)
        if !ids.isEmpty { retractBanners(ids) }
    }

    func retractPaneBanners(wid: Int? = nil, pane: Int? = nil, ws: String? = nil) {
        var ids = Set<String>()
        if let wid, let pane, let s = paneBannerIDs["pane:\(wid):\(pane)"] { ids.formUnion(s) }
        if let ws, !ws.isEmpty, let s = paneBannerIDs["ws:\(ws)"] { ids.formUnion(s) }
        if !ids.isEmpty { retractBanners(Array(ids)) }
    }
    private var openedBanners = Set<String>()
    private func rememberOpened(_ key: String) -> Bool {
        if openedBanners.count >= 1000 { openedBanners.removeAll(keepingCapacity: false) }
        return openedBanners.insert(key).inserted
    }
    private func bannerKey(for q: Question) -> String {
        let h = askedOn(q)
        let prefix = sameHost(h, host) ? "" : hostNorm(h) + ":"
        if !q.ping { return prefix + "chat:\(q.id.uuidString)" }
        return prefix + (q.key ?? "question:\(q.text)")
    }

    func logNotify(pingKind: String, shown: Bool, why: String, reply: Bool) {
        if Self.suppressNotifyDiag { return }
        let pk = Self.normalizePingKind(pingKind)
        let reason = Self.notifyWhyTokens.contains(why) ? why : (shown ? "shown" : "other")
        Diag.event("notify", ["ping_kind": pk, "shown": shown, "why": reason, "reply": reply])
    }

    /// Logs `ping_open {ping_kind, via, age_s}` once per ping on first open (banner, glance, queue, inbox, board).
    func recordPingOpen(_ q: Question, via: String, now: Date = Date()) {
        guard Self.pingOpenViaTokens.contains(via) else { return }
        guard let idx = questions.firstIndex(where: { $0.id == q.id }) else {
            guard q.openedAt == nil, rememberOpened("q:\(q.id.uuidString)") else { return }
            emitPingOpen(pingKind: q.kind ?? Self.normalizePingKind(nil, key: q.key), via: via, since: q.ts, now: now)
            return
        }
        guard questions[idx].openedAt == nil else { return }
        questions[idx].openedAt = now  // a held one keeps its morning banner: a background queue's selection opens it too
        activeBannerIDs.remove(bannerKey(for: questions[idx]))
        emitPingOpen(pingKind: questions[idx].kind ?? Self.normalizePingKind(nil, key: questions[idx].key), via: via, since: questions[idx].ts, now: now)
    }

    func recordPingOpen(id: UUID, via: String, now: Date = Date()) {
        guard let q = questions.first(where: { $0.id == id }) else { return }
        recordPingOpen(q, via: via, now: now)
    }

    func recordPingOpen(info: [AnyHashable: Any], via: String = "banner", now: Date = Date()) {
        if let bid = info["bannerID"] as? String { untrackBannerIDs([bid]) }
        guard Self.pingOpenViaTokens.contains(via) else { return }
        if let qidStr = info["questionID"] as? String, let qid = UUID(uuidString: qidStr),
           let q = questions.first(where: { $0.id == qid }) {
            recordPingOpen(q, via: via, now: now)
            return
        }
        if let oid = info["openID"] as? String {
            guard rememberOpened(oid) else { return }
        }
        let pk = Self.normalizePingKind(info["pingKind"] as? String)
        let ts = (info["pingTs"] as? NSNumber).map { Date(timeIntervalSince1970: $0.doubleValue) }
        emitPingOpen(pingKind: pk, via: via, since: ts, now: now)
    }

    func recordAgentPromptOpen(key: String, idleHours: Double?, via: String, now: Date = Date()) {
        guard Self.pingOpenViaTokens.contains(via), rememberOpened("prompt:\(key)") else { return }
        let since = idleHours.flatMap { $0 >= 0 ? now.addingTimeInterval(-$0 * 3600) : nil }
        emitPingOpen(pingKind: "agent-waiting", via: via, since: since, now: now)
    }

    private func emitPingOpen(pingKind: String, via: String, since: Date?, now: Date) {
        guard !Self.suppressNotifyDiag, Self.pingOpenViaTokens.contains(via) else { return }
        var fields: [String: Any] = ["ping_kind": Self.normalizePingKind(pingKind), "via": via]
        if let since {
            let age = max(0.0, now.timeIntervalSince(since))
            fields["age_s"] = (age * 10).rounded() / 10
        }
        Diag.event("ping_open", fields)
    }

    // MARK: The Desk: scheduled rounds and daily interrupt budget (#644)

    static var defaultRoundTimes: [String] { AppSettings.defaultRoundTimes }
    static var defaultBannerBudget: Int { AppSettings.defaultBannerBudget }
    static var defaultAlwaysInterrupt: [String] { AppSettings.defaultAlwaysInterrupt }
    static let roundCatchUpSecs: TimeInterval = 30 * 60

    struct RoundState: Equatable {
        let slot: String
        let n: Int
        let settled: Int
    }

    var roundTimes: [String] { get { settings.roundTimes } set { settings.roundTimes = newValue } }
    var briefsEnabled: Bool { get { settings.briefsEnabled } set { settings.briefsEnabled = newValue } }
    var speakBriefs: Bool { get { settings.speakBriefs } set { settings.speakBriefs = newValue } }
    @Published var roundTimesDraft = ""  // the Settings field's text: syncDeskDrafts fills it when the pane appears
    var bannerBudget: Int { get { settings.bannerBudget } set { settings.bannerBudget = newValue } }
    var alwaysInterrupt: [String] { get { settings.alwaysInterrupt } set { settings.alwaysInterrupt = newValue } }
    @Published var alwaysInterruptDraft = ""
    func syncDeskDrafts() {
        roundTimesDraft = roundTimes.joined(separator: ", "); roundTimesError = nil  // the saved times again: nothing invalid shows
        alwaysInterruptDraft = alwaysInterrupt.joined(separator: ", "); alwaysInterruptError = nil
    }
    /// Set when the last edit had a time that isn't one (25:00, 9:72): nothing was saved, so a typo never silently turns rounds off.
    @Published var roundTimesError: String?
    func commitRoundTimes() {
        let bad = Self.invalidRoundTimes(roundTimesDraft)
        guard bad.isEmpty else {
            let kept = roundTimes.isEmpty ? "Rounds stay off." : "Kept \(roundTimes.joined(separator: ", "))."
            roundTimesError = "\(bad.joined(separator: ", ")) \(bad.count == 1 ? "isn’t a time" : "aren’t times") (HH:MM, 00:00–23:59). \(kept)"
            return
        }
        let parsed = Self.parseRoundTimesCSV(roundTimesDraft)
        let changed = parsed != roundTimes
        roundTimesError = nil
        roundTimes = parsed
        roundTimesDraft = parsed.joined(separator: ", ")
        let hostDrifted = autonomy.map { needsRoundTimesSync($0) } ?? false
        if (changed || hostDrifted) && !unittest {
            syncedRoundKey = roundTimesSyncKey(parsed)
            setAutonomy(roundTimesSyncArgs(parsed))
        }
    }
    /// As roundTimesError: an entry that can't be a ping kind ("ci outage") is named, and nothing is saved, instead of dropping it.
    @Published var alwaysInterruptError: String?
    func commitAlwaysInterrupt() {
        let bad = Self.alwaysInterruptEntries(alwaysInterruptDraft).filter { Self.parseAlwaysInterruptCSV($0).isEmpty }
        guard bad.isEmpty else {
            let kept = alwaysInterrupt.isEmpty ? "The list stays empty." : "Kept \(alwaysInterrupt.joined(separator: ", "))."
            alwaysInterruptError = "\(bad.joined(separator: ", ")) \(bad.count == 1 ? "isn’t a ping kind" : "aren’t ping kinds") (like ci-outage, no spaces). \(kept)"
            return
        }
        alwaysInterruptError = nil
        let parsed = Self.parseAlwaysInterruptCSV(alwaysInterruptDraft)
        alwaysInterrupt = parsed
        alwaysInterruptDraft = parsed.joined(separator: ", ")
    }
    /// Desk items settled without you since the last round: `deskSettled` counts ones older than any slot still to be checked
    /// (an older build's count, or the oldest past 500 that settled before the last slot time), `deskSettledTs` holds when the
    /// rest settled (epoch secs, the resolve line's `ts`). A round counts only those settled before its slot time, so one
    /// settling after an empty slot waits for the next round.
    var deskSettledBase: Int { max(0, ud.integer(forKey: "deskSettled")) }
    var deskSettledBaseTs: Double { ud.double(forKey: "deskSettledBaseTs") }  // the latest folded into the base: it counts only for a slot after that
    var deskSettledTimes: [Double] { ud.array(forKey: "deskSettledTs") as? [Double] ?? [] }
    /// foldBefore: past 500 timestamps, only ones before it fold into the base (the last slot time passed: every later
    /// round's cutoff is past it, so they count the same there); newer ones keep their time, so no fold straddles a slot.
    func setDeskSettled(base: Int, baseTs: Double = 0, times: [Double], foldBefore: Double = 0) {
        let sorted = times.sorted()
        let over = min(max(0, sorted.count - 500), sorted.prefix { $0 < foldBefore }.count)
        let folded = sorted.prefix(over).max() ?? 0
        ud.set(max(0, base) + over, forKey: "deskSettled"); ud.set(Array(sorted.dropFirst(over)), forKey: "deskSettledTs")
        ud.set(max(base > 0 ? baseTs : 0, folded), forKey: "deskSettledBaseTs")
    }
    /// The latest round slot time at or before `now` (today's or yesterday's), nil with no round times.
    func lastSlotTime(before now: Date, calendar: Calendar = .current) -> Date? {
        var best: Date?
        for dayOffset in [-1, 0] {
            guard let base = calendar.date(byAdding: .day, value: dayOffset, to: now) else { continue }
            var comps = calendar.dateComponents([.year, .month, .day], from: base)
            for s in Self.parseRoundTimes(roundTimes) {
                comps.hour = s.hour; comps.minute = s.minute; comps.second = 0
                if let d = calendar.date(from: comps), d <= now, best.map({ d > $0 }) ?? true { best = d }
            }
        }
        return best
    }
    var deskSettledSinceLastRound: Int {
        get { deskSettledBase + deskSettledTimes.count }
        set { setDeskSettled(base: newValue, times: []) }
    }
    func noteDeskSettled(at ts: Date, now: Date = Date(), calendar: Calendar = .current) {
        let foldBefore = Self.parseRoundTimes(roundTimes).isEmpty ? Double.infinity : lastSlotTime(before: now, calendar: calendar)?.timeIntervalSince1970 ?? 0
        setDeskSettled(base: deskSettledBase, baseTs: deskSettledBaseTs, times: deskSettledTimes + [ts.timeIntervalSince1970], foldBefore: foldBefore)
    }
    var lastRoundSlot: String {
        get { ud.string(forKey: "lastRoundSlot") ?? "" }
        set { ud.set(newValue, forKey: "lastRoundSlot") }
    }
    var lastBriefSlot: String {
        get { ud.string(forKey: "lastBriefSlot") ?? "" }
        set { ud.set(newValue, forKey: "lastBriefSlot") }
    }
    private var briefCaughtUp = false
    private var briefInFlightSlot: String?
    private var briefRequestGen: UInt64 = 0
    private var briefRetryAfter: Date = .distantPast
    func resetBriefRuntimeState() {
        lastBriefSlot = ""
        briefInFlightSlot = nil
        briefRequestGen &+= 1
        briefRetryAfter = .distantPast
        briefCaughtUp = true
    }
    /// Test hook overriding the SSH call to `scripts/brief.py` (params: kind, slotKey, awayUntil, completion).
    var briefRunner: ((String, String, String?, @escaping (BriefPayload?) -> Void) -> Void)?
    /// The round whose banner fired and whose queue hasn't been worked yet: kept in `ud`, so a restart (or a banner Quiet
    /// held back) still opens "Start round" with its settled count.
    var pendingRound: RoundState? {
        get {
            guard let d = ud.dictionary(forKey: "pendingRound"), let slot = d["slot"] as? String, !slot.isEmpty else { return nil }
            return RoundState(slot: slot, n: max(0, d["n"] as? Int ?? 0), settled: max(0, d["settled"] as? Int ?? 0))
        }
        set {
            if let r = newValue { ud.set(["slot": r.slot, "n": r.n, "settled": r.settled], forKey: "pendingRound") } else { ud.removeObject(forKey: "pendingRound") }
        }
    }
    /// The slots rounds were logged for (the last 8, a couple of days): a click on one's banner after reopens the queue without its settled count again.
    var recordedRoundSlots: [String] {
        get { ud.stringArray(forKey: "recordedRoundSlots") ?? [] }
        set { ud.set(Array(newValue.suffix(8)), forKey: "recordedRoundSlots") }
    }
    /// A slot that was empty when checked: it stays open in its window only for pings from before it, the outbox replaying after a
    /// launch or wake. Kept in `ud`, so a relaunch inside its window doesn't announce a question asked after it (verify send-back).
    var emptySlot: String {
        get { ud.string(forKey: "deskEmptySlot") ?? "" }
        set { ud.set(newValue, forKey: "deskEmptySlot") }
    }
    /// The round's inputs are in: the board from every host it streams, and each outbox's backlog (App.deskInputsReady). Until
    /// then a launch has no workspaces yet, so a slot is neither announced short nor marked empty (verify send-back: 10 of 12,
    /// and a board-only catch-up skipped). A host that never answers stops holding it back after `deskReadyWait`.
    var deskReady = false
    var deskSince = Date()
    static let deskReadyWait: TimeInterval = 180
    /// A slot due at launch stays due until the first check with its inputs in, however long they take (verify review: a launch
    /// at 08:59:58 must still get 08:30's round, and one whose host is out until 09:04 too). Only slots before the launch.
    private var deskCaughtUp = false
    /// App.deskInputsReady's rule: the board from every host it streams (the server's, and this Mac's when macSide; with greenlight
    /// on this Mac, either), each outbox's backlog read, and no cut-off answer still waiting for its host's word.
    static func deskInputsReady(hostLocal: Bool, macSide: Bool, serverBoard: Bool, localBoard: Bool, serverOutbox: Bool, localOutbox: Bool, reconciled: Bool) -> Bool {
        let board = hostLocal ? serverBoard || localBoard : serverBoard && (!macSide || localBoard)
        return board && serverOutbox && (!macSide || localOutbox) && reconciled
    }
    /// Each host's outbox length when its tail started (its `#start` line): once that many lines are read, its backlog is in.
    private(set) var outboxEnd = [String: Int]()
    func outboxReplayed(_ h: String) -> Bool { outboxEnd[hostNorm(h)].map { seen(h) >= $0 } ?? false }
    func roundBannerSettled(slot: String, settled: Int) -> Int { !slot.isEmpty && recordedRoundSlots.contains(slot) ? 0 : max(0, settled) }

    var alwaysInterruptSet: Set<String> {
        Set(alwaysInterrupt.map { Self.normalizePingKind($0) })
    }

    static func parseRoundTimes(_ raw: [String]) -> [(hour: Int, minute: Int, label: String)] {
        var seen = Set<Int>()
        var out: [(hour: Int, minute: Int, label: String)] = []
        for item in raw {
            let s = item.trimmingCharacters(in: .whitespacesAndNewlines)
            let parts = s.split(separator: ":", omittingEmptySubsequences: false)
            guard parts.count == 2,
                  let h = Int(parts[0]), let m = Int(parts[1]),
                  (0...23).contains(h), (0...59).contains(m) else { continue }
            let key = h * 60 + m
            if seen.insert(key).inserted {
                out.append((h, m, String(format: "%02d:%02d", h, m)))
            }
        }
        return out.sorted { ($0.hour * 60 + $0.minute) < ($1.hour * 60 + $1.minute) }
    }

    static func roundTimeTokens(_ text: String) -> [String] { text.split(whereSeparator: { $0 == "," || $0.isWhitespace }).map(String.init) }
    static func parseRoundTimesCSV(_ text: String) -> [String] { parseRoundTimes(roundTimeTokens(text)).map(\.label) }
    static func invalidRoundTimes(_ text: String) -> [String] { roundTimeTokens(text).filter { parseRoundTimes([$0]).isEmpty } }

    static func alwaysInterruptEntries(_ text: String) -> [String] {
        text.split(whereSeparator: { $0 == "," || $0 == "\n" }).map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    }
    static func parseAlwaysInterruptCSV(_ text: String) -> [String] {
        var seen = Set<String>()
        var out: [String] = []
        for trimmed in alwaysInterruptEntries(text) {
            let tok = normalizePingKind(trimmed)
            guard tok != "other" || trimmed.lowercased() == "other" else { continue }
            if seen.insert(tok).inserted { out.append(tok) }
        }
        return out
    }

    static func localDayKey(_ date: Date, calendar: Calendar = .current) -> String {
        let c = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }

    func bannerBudgetUsed(on now: Date = Date(), calendar: Calendar = .autoupdatingCurrent) -> Int {
        let day = Self.localDayKey(now, calendar: calendar)
        guard ud.string(forKey: "bannerBudgetDay") == day else { return 0 }
        return max(0, ud.integer(forKey: "bannerBudgetUsed"))
    }

    private func setBannerBudgetUsed(_ count: Int, day: String) {
        ud.set(day, forKey: "bannerBudgetDay")
        ud.set(max(0, count), forKey: "bannerBudgetUsed")
    }

    func resetBannerBudget() {
        ud.removeObject(forKey: "bannerBudgetDay")
        ud.removeObject(forKey: "bannerBudgetUsed")
    }

    /// Remaining daily interrupt budget (`nil` when unlimited, `0` when rounds-only or spent).
    func bannerBudgetRemaining(on now: Date = Date(), calendar: Calendar = .autoupdatingCurrent) -> Int? {
        guard bannerBudget >= 0 else { return nil }
        return max(0, bannerBudget - bannerBudgetUsed(on: now, calendar: calendar))
    }

    /// Next scheduled Desk round label (`"HH:MM"`) strictly after `now`, accounting for away hours holding a round until wake (#650).
    func nextRoundSlot(after now: Date, calendar: Calendar = .current, away: AwayHours? = nil) -> String? {
        let slots = Self.parseRoundTimes(roundTimes)
        guard !slots.isEmpty else { return nil }
        let cfg = away ?? awayHoursConfig
        var earliest: (date: Date, label: String)?
        for dayOffset in [0, 1] {
            guard let baseDate = calendar.date(byAdding: .day, value: dayOffset, to: now) else { continue }
            let dayParts = calendar.dateComponents([.year, .month, .day], from: baseDate)
            for s in slots {
                var comps = dayParts; comps.hour = s.hour; comps.minute = s.minute; comps.second = 0
                guard let d = calendar.date(from: comps), d > now else { continue }
                if earliest == nil || d < earliest!.date { earliest = (d, s.label) }
            }
            if earliest != nil { break }
        }
        guard let next = earliest else { return nil }
        if cfg.isActive && cfg.isAway(at: next.date, calendar: calendar) {
            return AwayHours.formatMinutes(cfg.endMinutes)
        }
        return next.label
    }

    /// Formatted end time (`"HH:MM"`) when currently inside active away hours, else `nil`.
    func activeAwayUntil(at now: Date, calendar: Calendar = .current) -> String? {
        let cfg = awayHoursConfig
        guard cfg.isActive, cfg.isAway(at: now, calendar: calendar) else { return nil }
        return AwayHours.formatMinutes(cfg.endMinutes)
    }

    private func deskScheduleSnapshot(now: Date? = nil, calendar: Calendar? = nil)
        -> (scheduleNow: Date, nextRound: String?, budgetLeft: Int?, awayUntil: String?, quiet: Bool) {
        let scheduleNow = now ?? awayClock(), scheduleCal = calendar ?? awayCalendar
        let budgetNow = now ?? Date(), budgetCal = calendar ?? .autoupdatingCurrent
        return (scheduleNow,
                nextRoundSlot(after: scheduleNow, calendar: scheduleCal),
                bannerBudgetRemaining(on: budgetNow, calendar: budgetCal),
                activeAwayUntil(at: scheduleNow, calendar: scheduleCal),
                ud.bool(forKey: "quiet"))
    }

    /// Desk schedule/budget summary pushed inside `mc.decisions` for Center's top bar (#650).
    func deskSummaryDict(now: Date? = nil, calendar: Calendar? = nil) -> [String: Any] {
        let s = deskScheduleSnapshot(now: now, calendar: calendar)
        return [
            "nextRound": s.nextRound ?? NSNull(),
            "budgetLeft": s.budgetLeft ?? NSNull(),
            "budgetTotal": bannerBudget,
            "awayUntil": s.awayUntil ?? NSNull(),
            "quiet": s.quiet,
        ]
    }

    /// Compact change-detection key for `deskSummaryDict` + `pendingRound` so `App.tick()` pushes updates only on change.
    func deskStateSig(now: Date? = nil, calendar: Calendar? = nil) -> String {
        let s = deskScheduleSnapshot(now: now, calendar: calendar)
        let pr = pendingRound.map { "\($0.slot):\($0.n):\($0.settled)" } ?? ""
        return "\(s.nextRound ?? "")|\(s.budgetLeft.map(String.init) ?? "u")|\(bannerBudget)|\(s.awayUntil ?? "")|\(s.quiet)|\(pr)"
    }

    /// App-wide "All clear until …" status driven by the Desk's next round, interrupt budget, and open banners (#650).
    func currentDeskStatus(workingCount: Int, now: Date? = nil, calendar: Calendar? = nil) -> DeskStatus {
        let s = deskScheduleSnapshot(now: now, calendar: calendar)
        let banners = appScopedBannerWaiting
        let topBanner = banners.first
        let totalDecisions = roundDecisionCount(scope: nil, now: s.scheduleNow)
        let actionableBannerCount = banners.filter { !$0.ping || !$0.options.isEmpty }.count
        let roundOnlyDecisions = max(0, totalDecisions - actionableBannerCount)
        return deskStatus(
            workingCount: workingCount,
            bannerWaiting: banners.count,
            topBannerShortReason: topBanner?.bannerShortReason,
            topBannerReason: topBanner?.bannerReason,
            roundDecisions: roundOnlyDecisions,
            pendingRoundSlot: pendingRound?.slot,
            pendingRoundSettled: pendingRound?.settled ?? 0,
            nextRound: s.nextRound,
            budgetLeft: s.budgetLeft,
            budgetTotal: bannerBudget,
            awayUntil: s.awayUntil,
            quiet: s.quiet
        )
    }

    /// Actionable decisions waiting across pings, Chief approvals, and board workspaces (matches dashboard.html's dqCount).
    /// When `scope` is nil, counts across `visibleScopes()` (app-wide Desk round); when `scope` is provided, counts for that single window (#664).
    func roundDecisionCount(pingsFrom source: Core? = nil, scope: ProjectScope? = nil, now: Date = Date()) -> Int {
        let pingSource = source ?? self
        let scopes = scope.map { [$0] } ?? visibleScopes()
        let trees = pingSource.treesProvider()
        let outboxPings = pingSource.waiting.filter {
            ($0.ping || source == nil) && (!$0.ping || !$0.options.isEmpty)
                && anyScopeMatchesPing(ws: $0.targetWorkspaces, pingHost: pingSource.askedOn($0), in: scopes, pucks: pingSource.pucks, trees: trees)
        }.count
        let ownTrees = source == nil ? [] : treesProvider()
        let ownPings = source == nil ? 0 : waiting.filter {
            !$0.ping && anyScopeMatchesPing(ws: $0.targetWorkspaces, pingHost: askedOn($0), in: scopes, pucks: pucks, trees: ownTrees)
        }.count
        let actionablePings = outboxPings + ownPings
        let openApprovals = pendingApprovalCount(at: now)
        // a workspace an open question names (board-only pings too) is lifted to "needs" by the page's lift(): its question is
        // the decision, so dqAll offers no separate raised row for it (askedKey matches its askedHere, host by host)
        let asked = Set(pingSource.openQuestions.flatMap { q in (q.ws ?? []).map { askedKey($0, pingSource.askedOn(q)) } })
        var boardDecisions = 0
        for p in appScopedPucks(pingSource.pucks, scopes: scopes, trees: trees) {
            let owner = p["owner"] as? String ?? ""
            let hidden = p["hidden"] as? Bool ?? false
            if hidden || owner == "parked" { continue }
            let wasAsked = asked.contains(askedKey(p["name"] as? String ?? "", p["_runHost"] as? String))
            if agentState(p) == "waiting", p["deciding"] as? Bool != true || wasAsked { boardDecisions += 1 }  // deciding: Chief answers it (dqAll)
            if p["steward_drift"] != nil && !(p["steward_drift"] is NSNull) { boardDecisions += 1 }
            if p["state"] as? String == "raised" && !wasAsked { boardDecisions += 1 }
        }
        return actionablePings + openApprovals + boardDecisions
    }

    /// Maps a round slot label (`"HH:MM"`) to `"morning"` (first day round), `"handoff"` (last day round, when >= 2 day rounds),
    /// or `nil` (mid-day rounds or slots inside away hours). Day order starts at away-hours end (or 04:00 when away hours are inactive).
    static func roundBriefKind(slotLabel: String, roundTimes: [String], away: AwayHours) -> String? {
        let parsed = parseRoundTimes(roundTimes)
        let daySlots = parsed.filter { !away.isAway(minutes: $0.hour * 60 + $0.minute) }
        guard !daySlots.isEmpty else { return nil }
        let wakeMin = away.isActive ? AwayHours.clampMinutes(away.endMinutes) : 4 * 60
        let ordered = daySlots.sorted {
            let a = ($0.hour * 60 + $0.minute - wakeMin + 1440) % 1440
            let b = ($1.hour * 60 + $1.minute - wakeMin + 1440) % 1440
            return a < b
        }
        if ordered.first?.label == slotLabel { return "morning" }
        if ordered.count >= 2 && ordered.last?.label == slotLabel { return "handoff" }
        return nil
    }

    private func dueRoundSlot(now: Date, calendar: Calendar, launchWindow: Bool) -> (slotKey: String, label: String, date: Date)? {
        let slots = Self.parseRoundTimes(roundTimes)
        guard !slots.isEmpty else { return nil }
        var due: (slotKey: String, label: String, date: Date)?
        var latestPast = Date.distantPast
        for dayOffset in [-1, 0] {
            guard let baseDate = calendar.date(byAdding: .day, value: dayOffset, to: now) else { continue }
            let dayParts = calendar.dateComponents([.year, .month, .day], from: baseDate)
            for s in slots {
                var comps = dayParts; comps.hour = s.hour; comps.minute = s.minute; comps.second = 0
                if let d = calendar.date(from: comps), d <= now, d > latestPast { latestPast = d }
            }
        }
        for dayOffset in [-1, 0] {
            guard let baseDate = calendar.date(byAdding: .day, value: dayOffset, to: now) else { continue }
            let day = Self.localDayKey(baseDate, calendar: calendar)
            let dayParts = calendar.dateComponents([.year, .month, .day], from: baseDate)
            for s in slots {
                var comps = dayParts
                comps.hour = s.hour; comps.minute = s.minute; comps.second = 0
                guard let slotDate = calendar.date(from: comps) else { continue }
                let delta = now.timeIntervalSince(slotDate)
                let dueAtLaunch = launchWindow && slotDate == latestPast && slotDate <= deskSince && deskSince.timeIntervalSince(slotDate) < Self.roundCatchUpSecs
                if delta >= 0 && (delta < Self.roundCatchUpSecs || dueAtLaunch) {
                    if due == nil || slotDate > due!.date { due = ("\(day) \(s.label)", s.label, slotDate) }
                }
            }
        }
        return due
    }

    /// Checks whether a scheduled round slot is due; fires at most once per slot, and only sets `pendingRound`.
    @discardableResult
    func checkRound(now: Date = Date(), calendar: Calendar = .current) -> RoundState? {
        let timedOut = now.timeIntervalSince(deskSince) >= Self.deskReadyWait
        let launchWindow = !deskCaughtUp  // until a check with every input in, a slot due at launch stays due
        if deskReady { deskCaughtUp = true }  // with rounds off too: turning them on later never reaches back to the launch
        guard deskReady || timedOut else { return nil }
        guard let due = dueRoundSlot(now: now, calendar: calendar, launchWindow: launchWindow), due.slotKey != lastRoundSlot else { return nil }
        let n = roundDecisionCount(now: now)
        let settledTimes = deskSettledTimes, cutoff = due.date.timeIntervalSince1970
        let baseIn = deskSettledBaseTs < cutoff ? deskSettledBase : 0  // folded ones all settled before this slot, or all wait with the rest
        let settled = baseIn + settledTimes.filter { $0 < cutoff }.count  // settled at or after the slot time (whole seconds): the next round's
        guard n > 0 || settled > 0 else {
            if deskReady { emptySlot = due.slotKey }  // past the wait with a host still out, the board may be missing: not known empty
            return nil
        }
        if emptySlot == due.slotKey && settled == 0 && !appScopedWaiting.contains(where: { (!$0.ping || !$0.options.isEmpty) && $0.ts <= due.date }) {
            return nil  // empty at its time, and only newer items since: they had their own banners and wait for the next round
        }
        lastRoundSlot = due.slotKey; deskCaughtUp = true  // fired: the launch's slot is spent
        setDeskSettled(base: deskSettledBase - baseIn, baseTs: deskSettledBaseTs, times: settledTimes.filter { $0 >= cutoff })
        let state = RoundState(slot: due.slotKey, n: n, settled: settled)
        pendingRound = state  // the menu bar and Center say so; no notification
        return state
    }

    /// Checks whether Chief's morning brief (first day round) or end-of-day handoff (last day round) is due.
    /// Fires at most once per slot, even when N == 0 and settled == 0 (empty-state brief). Returns the kind dispatched, if any.
    @discardableResult
    func checkBrief(now: Date = Date(), calendar: Calendar = .current) -> String? {
        let timedOut = now.timeIntervalSince(deskSince) >= Self.deskReadyWait
        let launchWindow = !briefCaughtUp
        guard session == 0, briefsEnabled, deskReady || timedOut else {
            if deskReady && !briefsEnabled { briefCaughtUp = true }  // turning briefs on later never reaches back to the launch
            return nil
        }
        guard now >= briefRetryAfter else { return nil }
        let away = awayHoursConfig
        guard let due = dueRoundSlot(now: now, calendar: calendar, launchWindow: launchWindow),
              let kind = Self.roundBriefKind(slotLabel: due.label, roundTimes: roundTimes, away: away),
              due.slotKey != lastBriefSlot,
              briefInFlightSlot != due.slotKey else {
            if deskReady && briefInFlightSlot == nil { briefCaughtUp = true }
            return nil
        }
        briefInFlightSlot = due.slotKey
        briefRequestGen &+= 1
        let reqGen = briefRequestGen
        let awayUntil = kind == "handoff" && away.isActive ? AwayHours.formatMinutes(away.endMinutes) : nil
        let finish: (BriefPayload?) -> Void = { [weak self] payload in
            let work = {
                guard let self else { return }
                let wasActive = self.briefInFlightSlot == due.slotKey && self.briefRequestGen == reqGen
                if wasActive { self.briefInFlightSlot = nil }
                guard wasActive, self.briefsEnabled, self.lastBriefSlot != due.slotKey else { return }
                let doneAt = max(now, self.awayClock())
                guard let payload, !payload.markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                    self.briefRetryAfter = doneAt.addingTimeInterval(60)
                    return
                }
                self.briefCaughtUp = true
                self.lastBriefSlot = due.slotKey
                self.deliverBrief(payload, now: doneAt, calendar: calendar)
            }
            if Thread.isMainThread { work() } else { DispatchQueue.main.async(execute: work) }
        }
        if let runner = briefRunner {
            runner(kind, due.slotKey, awayUntil, finish)
        } else {
            runBriefScript(kind: kind, awayUntil: awayUntil, done: finish)
        }
        return kind
    }

    private func runBriefScript(kind: String, awayUntil: String?, done: @escaping (BriefPayload?) -> Void) {
        var args = "/brief.py \(kind) --json --record"
        if uitest { args += " --no-model" }
        if let u = awayUntil, !u.isEmpty { args += " --away-until \(shellQuote(u))" }
        var server: BriefPayload?, mac: BriefPayload?
        var left = macSide ? 2 : 1
        func arrived() {  // both land on the main thread
            left -= 1
            if left == 0 { done(Self.mergeBriefs(server: server, mac: mac)) }
        }
        executor.run(py + args) { result in
            server = result.succeeded ? result.decode(BriefPayload.self) : nil
            arrived()
        }
        guard macSide else { return }
        executor.run(pyCmd(on: "local") + args, on: "local") { result in
            mac = result.succeeded ? result.decode(BriefPayload.self) : nil
            arrived()
        }
    }

    /// One brief from the server's and this Mac's own. Without the server's there is none yet: checkBrief asks again.
    static func mergeBriefs(server: BriefPayload?, mac: BriefPayload?) -> BriefPayload? {
        guard let server, let mac, !mac.empty else { return server }
        let body = mac.markdown.replacingOccurrences(of: #"^\*\*[^*\n]+\*\*\n+"#, with: "", options: .regularExpression)  // its own title line
        return BriefPayload(kind: server.kind, headline: server.empty ? mac.headline : "\(server.headline); on this Mac: \(mac.headline)",
                            markdown: server.markdown + "\n\n## On this Mac\n\n" + body,
                            spoken: server.empty ? mac.spoken : "\(server.spoken) On this Mac: \(mac.spoken)", empty: false)
    }

    /// Delivers a brief/handoff to Center's chat, with no notification, and optionally speaks it on the voice stage.
    func deliverBrief(_ payload: BriefPayload, now: Date = Date(), calendar: Calendar = .current) {
        let md = payload.markdown.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !md.isEmpty else { return }
        msgs.append(Msg(.greenlight, md))
        if !popoverShown() { missed += 1 }
        let pk = payload.kind == "morning" ? "morning-brief" : "eod-handoff"
        let quietOrAway = ud.bool(forKey: "quiet") || awayHoursConfig.shouldHold(pingKind: pk, at: now, calendar: calendar)
        if speakBriefs && !quietOrAway && !payload.spoken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let body = payload.headline.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                ? String(md.prefix(160))
                : payload.headline
            voice.presentBrief(title: body, markdown: md, spoken: payload.spoken)
        }
    }

    /// slot: the round's slot ("" for one started by hand with none pending); only that slot's pending round clears.
    func recordRound(slot: String = "", n: Int, settled: Int, answered: Int, secs: Double) {
        let settledOnce = roundBannerSettled(slot: slot, settled: settled)  // a slot already logged (a second window, Start next) counts its settled once
        if !slot.isEmpty {
            if pendingRound?.slot == slot { pendingRound = nil }
            if !recordedRoundSlots.contains(slot) { recordedRoundSlots.append(slot) }
            retractBanners(["round:\(slot)"])
        } else if !roundBannerIDs.isEmpty {
            retractBanners(Array(roundBannerIDs))
        }
        if Self.suppressNotifyDiag { return }
        let clampedSecs = (max(0.0, secs) * 10).rounded() / 10
        Diag.event("round", ["n": max(0, n), "settled": settledOnce, "answered": max(0, answered), "secs": clampedSecs])
    }

    /// Why a banner for `pk` wouldn't show now (delivery policy, Quiet, window project scope, away hours), nil if it would. `away: false` skips the away check.
    private func bannerSuppression(_ pk: String, delivery: String, away: Bool = true, workspaces: [String]? = nil, pingHost: String? = nil) -> String? {
        if delivery != "banner" { return "policy_\(delivery)" }
        if ud.bool(forKey: "quiet") { return "quiet" }  // every window's chat: the glance's Quiet: the inbox and the menu bar count still say what waits
        if !allowsBanner(workspaces: workspaces, pingHost: pingHost) { return "project" }  // no open window includes this ping's project: stays in inbox, never spends budget (#664)
        if away && awayHoursConfig.shouldHold(pingKind: pk, at: awayClock(), calendar: awayCalendar) { return "away" }
        return nil
    }

    private func holdForAway(_ b: HeldBanner) {
        var b = b
        if let qid = b.questionID, let idx = questions.firstIndex(where: { $0.id == qid }) {
            if questions[idx].awayHeldAt == nil { questions[idx].awayHeldAt = b.heldAt }
        } else {
            b.questionID = nil
        }
        heldBanners.removeAll { $0.id == b.id || (b.questionID != nil && $0.questionID == b.questionID) }
        heldBanners.append(b)
        if heldBanners.filter({ $0.questionID == nil }).count > 50, let i = heldBanners.firstIndex(where: { $0.questionID == nil }) {
            heldBanners.remove(at: i)  // alerts only: a question's copy goes with its question; the morning shows the newest 3 alerts anyway
        }
    }

    private func post(_ b: HeldBanner) {
        notify(title: b.title, body: b.body, subtitle: b.subtitle, reply: b.reply, id: b.id, questionID: b.questionID, freeform: b.freeform,
               pane: b.pane, pingKind: b.pingKind, ts: b.ts, budget: b.budget, roundMeta: b.roundMeta, openChat: b.openChat, bypassAway: true,
               workspaces: b.workspaces, pingHost: b.pingHost)
    }

    /// Presents what away hours held once each item is due (AwayHours.isDue): one question as the banner it would have been,
    /// several as one round-up (the main window's opens the Decision Queue), and the newest three other alerts as their own.
    /// Held pings wait for their host's outbox to catch up (outboxCaughtUp), so one resolved meanwhile isn't shown. Returns how many it presented.
    @discardableResult
    func flushAwayHeld() -> Int {
        guard !heldBanners.isEmpty || questions.contains(where: { $0.awayHeldAt != nil }) else { return 0 }  // every tick: the cheap check first
        guard !ud.bool(forKey: "quiet") else { return 0 }  // Quiet would drop them: they wait until it's off
        let now = awayClock(), cfg = awayHoursConfig
        var qs = questions, due: [Question] = [], changed = false
        let ready = scopeReady()
        for i in qs.indices {
            guard let at = qs[i].awayHeldAt else { continue }
            let q = qs[i], pk = q.kind ?? Self.normalizePingKind(nil, key: q.key)
            if q.answer == nil && q.deliveryPolicy == "banner" {
                guard cfg.isDue(heldAt: at, pingKind: pk, at: now, calendar: awayCalendar),
                      !q.ping || outboxCaughtUp(askedOn(q)),
                      q.targetWorkspaces.isEmpty || ready else { continue }
                due.append(q)
            }
            qs[i].awayHeldAt = nil; changed = true
            if let r = q.interrupt?.reason { qs[i].bannerReason = r.banner; qs[i].bannerShortReason = r.short }  // a round-up's questions say why too
        }
        if changed { questions = qs }  // one write, not one per question
        let byQuestion = Dictionary(heldBanners.compactMap { b in b.questionID.map { ($0, b) } }, uniquingKeysWith: { _, b in b })
        let held = Set(qs.filter { $0.awayHeldAt != nil }.map(\.id))
        var alerts: [HeldBanner] = []
        heldBanners.removeAll { b in
            if let qid = b.questionID { return !held.contains(qid) }  // presented now, or closed meanwhile
            guard cfg.isDue(heldAt: b.heldAt, pingKind: b.pingKind, at: now, calendar: awayCalendar),
                  (b.workspaces?.isEmpty ?? true) || ready else { return false }
            alerts.append(b); return true
        }
        var visibleDue: [Question] = []
        var deferredIDs = Set<UUID>()
        let budgetSpent = bannerBudget >= 0 && bannerBudgetUsed(on: Date(), calendar: .autoupdatingCurrent) >= bannerBudget
        let isBudgeted: (Question) -> Bool = { q in
            let pk = q.kind ?? Self.normalizePingKind(nil, key: q.key)
            return q.interrupt == nil && q.inQueue && q.budgetExempt != true && !self.alwaysInterruptSet.contains(pk)
                && (q.ping || pk == "check-in" || pk == "watch")
        }
        for q in due {
            if allowsBanner(workspaces: q.targetWorkspaces, pingHost: askedOn(q)) {
                visibleDue.append(q)
            } else {
                let pk = q.kind ?? Self.normalizePingKind(nil, key: q.key)
                if budgetSpent && isBudgeted(q) { deferredIDs.insert(q.id) }
                logNotify(pingKind: pk, shown: false, why: "project", reply: session == 0)
            }
        }
        if visibleDue.count == 1, let q = visibleDue.first {
            if let b = byQuestion[q.id] { post(b) } else {  // held before a restart: rebuilt from the question
                let pk = q.kind ?? Self.normalizePingKind(nil, key: q.key)
                let title = q.ping ? name : pk == "check-in" ? "\(name): what to work on next" : pk == "watch" ? "\(name) asks" : name
                let budget = isBudgeted(q)  // as ping() and a Chief turn spend it
                notify(title: title,
                       body: q.ping ? q.text : String(q.text.prefix(240)), subtitle: nil, id: bannerKey(for: q), questionID: q.id,
                       freeform: !q.ping, pingKind: pk, ts: q.ts, budget: budget, bypassAway: true,
                       workspaces: q.targetWorkspaces, pingHost: askedOn(q))
            }
        } else if visibleDue.count > 1 {
            // Multi-question morning round-up always banners; non-exempt items under Rounds-only/exhausted budget roll to the round (#650).
            if budgetSpent {
                for q in visibleDue where isBudgeted(q) { deferredIDs.insert(q.id) }
            }
            let lines = visibleDue.prefix(2).map { $0.text.split(whereSeparator: \.isNewline).first.map { String($0.prefix(90)) } ?? "" }
            let more = visibleDue.count > 2 ? "\n+\(visibleDue.count - 2) more in the Decision Queue." : ""
            let summaryWs = visibleDue.flatMap(\.targetWorkspaces)
            let summaryHosts = Set(visibleDue.map { hostNorm(askedOn($0)) })
            notify(title: "\(name): \(visibleDue.count) questions waited while you were away", body: lines.joined(separator: "\n") + more, subtitle: nil,
                   reply: false, id: "away-summary:\(session):\(UUID().uuidString)", pingKind: "away-summary", ts: visibleDue.map(\.ts).min() ?? now,
                   openQueue: session == 0, bypassAway: true,
                   workspaces: summaryWs.isEmpty ? nil : summaryWs, pingHost: summaryHosts.count == 1 ? visibleDue.first.map { askedOn($0) } : nil)  // only the main window's: a second window's click goes where its banners always have
        }
        if !deferredIDs.isEmpty {
            var updated = questions, didChange = false
            for i in updated.indices where deferredIDs.contains(updated[i].id) {
                if updated[i].deferredToRound != true || updated[i].bannerReason != nil || updated[i].bannerShortReason != nil {
                    updated[i].deferredToRound = true; updated[i].bannerReason = nil; updated[i].bannerShortReason = nil
                    didChange = true
                }
            }
            if didChange { questions = updated }
        }
        var visibleAlerts: [HeldBanner] = []
        for b in alerts {
            if allowsBanner(workspaces: b.workspaces, pingHost: b.pingHost) {
                visibleAlerts.append(b)
            } else {
                logNotify(pingKind: b.pingKind, shown: false, why: "project", reply: b.reply && session == 0)
            }
        }
        for b in visibleAlerts.suffix(3) { post(b) }  // a terminal alert keeps its own banner, so a click still opens its pane
        return visibleDue.count + min(visibleAlerts.count, 3)
    }

    /// Updates a question's banner/deferral metadata in a single `questions` write (only if changed).
    private func updateQuestionBanner(at idx: Int?, deferred: Bool?, breakWhy: (banner: String, short: String)?) {
        guard let idx, questions.indices.contains(idx) else { return }
        var q = questions[idx]
        let nextBanner = breakWhy?.banner
        let nextShort = breakWhy?.short
        guard q.deferredToRound != deferred || q.bannerReason != nextBanner || q.bannerShortReason != nextShort else { return }
        q.deferredToRound = deferred
        q.bannerReason = nextBanner
        q.bannerShortReason = nextShort
        questions[idx] = q
    }

    /// Same `id` (a workspace key) replaces that workspace's earlier banner in Notification Center instead of stacking.
    var lastBanner: [String: Any]?  // --uitest only: the last banner's userInfo
    func notify(title: String, body: String, subtitle: String?, reply: Bool = true, id: String? = nil, questionID: UUID? = nil, freeform: Bool = false,
                pane: [String: Any]? = nil, delivery: String = "banner", pingKind: String = "other", suppressWhy: String? = nil, ts: Date = Date(),
                budget: Bool = false, roundMeta: [String: Any]? = nil, now: Date? = nil, calendar: Calendar? = nil,
                openQueue: Bool = false, openChat: Bool = false, bypassAway: Bool = false, passive: Bool = false, workspaces: [String]? = nil, pingHost: String? = nil) {  // passive: Notification Center only, no pop-up or sound; pane: a Basement ping's {wid, pane, ws}, so a click opens that pane, not the inbox
        if Self.suppressNotifyDiag { return }  // a dev copy or --selftest doesn't repeat Greenlight's banners or log them
        let budgetNow = now ?? Date()
        let budgetCal = calendar ?? .autoupdatingCurrent
        let scheduleNow = now ?? awayClock()
        let scheduleCal = calendar ?? awayCalendar
        let pk = Self.normalizePingKind(pingKind)
        let canReply = reply && session == 0
        let policy = normalizeDelivery(delivery)  // desk and board pings wait in the queue or on their card, never as a banner
        let bid = id ?? UUID().uuidString
        let asked = suppressWhy.flatMap { $0.isEmpty ? nil : $0 }
        let ws = workspaces?.filter { !$0.isEmpty }
        let qIdx = questionID.flatMap { qid in questions.firstIndex(where: { $0.id == qid }) }
        let interrupt = qIdx.flatMap { questions[$0].interrupt }  // its host weighed it already: no budget, and this is what it says
        let isAlways = interrupt != nil || alwaysInterruptSet.contains(pk) || (qIdx.map { questions[$0].budgetExempt == true } == true)
        let overBudget = budget && !isAlways && bannerBudget >= 0 && bannerBudgetUsed(on: budgetNow, calendar: budgetCal) >= bannerBudget
        if let why = asked ?? bannerSuppression(pk, delivery: policy, away: !bypassAway && !passive, workspaces: ws, pingHost: pingHost) {  // passive: nothing to hold, and held it would sound in the morning
            let reholding = asked == nil && why == "away"
            if let id {
                let isHeld = heldBanners.contains(where: { $0.id == id })
                if activeBannerIDs.contains(id) || (!reholding && isHeld) {
                    retractBanners([id])
                } else if reholding && isHeld {
                    untrackBannerIDs([id])
                }
            }
            if reholding {  // held for the morning (flushAwayHeld), as it would have been posted
                holdForAway(HeldBanner(questionID: questionID, heldAt: awayClock(), title: title, body: body, subtitle: subtitle, reply: reply, id: bid,
                                       freeform: freeform, pane: pane, pingKind: pk, ts: ts, budget: budget, roundMeta: roundMeta,
                                       workspaces: ws?.isEmpty == false ? ws : nil, pingHost: pingHost, openChat: openChat))
                trackBannerID(bid, questionID: questionID, freeform: freeform, openChat: openChat, pane: pane)
            } else if asked == nil && (why == "quiet" || why == "project") {
                // Quiet and Project suppress the macOS banner without changing whether the item belongs to a round:
                // defer when away hours or an exhausted budget would also hold it; otherwise keep its break reason
                // so turning Quiet off or switching into that project still surfaces urgent items (#650).
                let inAway = !bypassAway && awayHoursConfig.shouldHold(pingKind: pk, at: scheduleNow, calendar: scheduleCal)
                if (inAway || overBudget) && interrupt == nil {
                    updateQuestionBanner(at: qIdx, deferred: true, breakWhy: nil)
                } else {
                    let whyBreak = interrupt?.reason ?? bannerBreakReason(pingKind: pk, subtitle: subtitle, alwaysInterrupt: isAlways, budgetUsed: nil,
                                                     budgetTotal: bannerBudget, isPane: pane != nil,
                                                     nextRound: nextRoundSlot(after: scheduleNow, calendar: scheduleCal),
                                                     hasRounds: !Self.parseRoundTimes(roundTimes).isEmpty)
                    updateQuestionBanner(at: qIdx, deferred: nil, breakWhy: whyBreak)
                }
            }
            logNotify(pingKind: pk, shown: false, why: why, reply: canReply)
            return
        }
        heldBanners.removeAll { $0.id == bid }  // a newer banner under this id: a held one is stale
        let didReplace = id.map { activeBannerIDs.contains($0) } == true
        let budgetApplies = budget && !didReplace && !isAlways && bannerBudget >= 0  // budget: a decision ping, which waits for the next round
        var spentBudgetCount: Int? = nil
        if budgetApplies {
            let day = Self.localDayKey(budgetNow, calendar: budgetCal)
            let used = bannerBudgetUsed(on: budgetNow, calendar: budgetCal)
            if used >= bannerBudget {
                updateQuestionBanner(at: qIdx, deferred: true, breakWhy: nil)
                logNotify(pingKind: pk, shown: false, why: "budget", reply: canReply)
                return
            }
            spentBudgetCount = used + 1
            setBannerBudgetUsed(used + 1, day: day)
        }
        let nextR = nextRoundSlot(after: scheduleNow, calendar: scheduleCal)
        let breakWhy = interrupt?.reason ?? bannerBreakReason(pingKind: pk, subtitle: subtitle, alwaysInterrupt: isAlways, budgetUsed: spentBudgetCount,
                                         budgetTotal: bannerBudget, isPane: pane != nil, nextRound: nextR,
                                         hasRounds: !Self.parseRoundTimes(roundTimes).isEmpty)
        updateQuestionBanner(at: qIdx, deferred: nil, breakWhy: breakWhy)
        let effectiveSubtitle = subtitle ?? breakWhy?.banner
        if let id { activeBannerIDs.insert(id) }
        trackBannerID(bid, questionID: questionID, freeform: freeform, openChat: openChat, pane: pane)
        var info: [String: Any] = ["title": title, "text": body, "bannerID": bid, "openID": UUID().uuidString, "pingKind": pk, "pingTs": ts.timeIntervalSince1970]
        if let effectiveSubtitle { info["subtitle"] = effectiveSubtitle }
        if let r = breakWhy?.banner { info["bannerReason"] = r }
        if let sr = breakWhy?.short { info["bannerShortReason"] = sr }
        if let questionID { info["questionID"] = questionID.uuidString }
        if freeform { info["freeform"] = true }
        if let pane { info["pane"] = pane }
        if let roundMeta { info["round"] = roundMeta }
        if openQueue { info["openQueue"] = true }
        if openChat { info["openChat"] = true }
        if passive { info["passive"] = true }
        if let ws, !ws.isEmpty { info["ws"] = ws }
        if let pingHost, !pingHost.isEmpty { info["pingHost"] = pingHost }
        if session > 0 { info["session"] = session }
        if uitest || unittest { lastBanner = info }  // the banner it would post: uitest clicks it through App.bannerClicked; unittest inspects it
        logNotify(pingKind: pk, shown: true, why: didReplace ? "replaced" : "shown", reply: canReply)
        if selftest || uitest || unittest { return }  // fake pings / --uitest / --unittest shouldn't pop banners on the real Mac
        let c = UNMutableNotificationContent()
        c.title = title
        if let effectiveSubtitle { c.subtitle = effectiveSubtitle }
        c.body = body
        if passive { c.interruptionLevel = .passive } else { c.sound = .default }
        if canReply { c.categoryIdentifier = "greenlight" }  // a banner reply goes to the main chat: a second window's has none
        c.userInfo = info
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: bid, content: c, trigger: nil))
    }

    // MARK: DWIM (forwarded to DwimStore)

    var toasts: [DwimToast] { get { dwimStore.toasts } set { dwimStore.toasts = newValue } }
    var toast: DwimToast? { dwimStore.toast }
    var latestUndoableToast: DwimToast? { dwimStore.latestUndoableToast }
    var focusName: String? { get { dwimStore.focusName } set { dwimStore.focusName = newValue } }
    var launchWorks: [UUID: DispatchWorkItem] { get { dwimStore.launchWorks } set { dwimStore.launchWorks = newValue } }
    var toastListeners: [UUID: (DwimToast?) -> Void] { get { dwimStore.toastListeners } set { dwimStore.toastListeners = newValue } }
    var plans: DwimPlans { get { dwimStore.plans } set { dwimStore.plans = newValue } }
    static var launchGrace: Double { DwimStore.launchGrace }
    static var toastFor: Double { DwimStore.toastFor }
    static var planDeadline: Double { DwimStore.planDeadline }
    var dwimJSON: (Any) -> String { get { dwimStore.dwimJSON } set { dwimStore.dwimJSON = newValue } }
    func cancelPlans() { dwimStore.cancelPlans() }
    func dwim(_ text: String, source: String, onToast: ((DwimToast?) -> Void)? = nil, otherwise: @escaping (String) -> Void) {
        dwimStore.dwim(text, source: source, onToast: onToast, otherwise: otherwise)
    }
    func show(_ t: DwimToast, for secs: Double?, onToast: ((DwimToast?) -> Void)? = nil) {
        dwimStore.show(t, for: secs, onToast: onToast)
    }
    func undoToast(_ id: UUID? = nil) { dwimStore.undoToast(id) }
}

