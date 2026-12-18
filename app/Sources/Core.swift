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

/// A Settings duration (Ride animation, Sidebar slide) clamped to 0–5 s; nil for NaN or ±∞, which the number field parses
/// from "NaN" / "∞". NaN slips through `min`/`max`, and ∞ is rejected too rather than snapped to 5, so the setter keeps the old value.
func clampedSeconds(_ v: Double) -> Double? { v.isFinite ? min(max(v, 0), 5) : nil }

/// A stored duration, or nil when it's missing or non-finite (a NaN saved before `clampedSeconds` rejected it).
func storedSeconds(_ key: String) -> Double? { (ud.object(forKey: key) as? Double).flatMap(clampedSeconds) }

final class Core: ObservableObject {
    /// 0: the main chat. n > 0: a second Greenlight Center window's own Chief (chat.py's CHAT_DIR chat-<n>, its own transcript and questions).
    let session: Int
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

    init(session: Int = 0) {
        self.session = session
        _chatOut = Published(initialValue: ud.bool(forKey: Core.chatOutKey(session)))
        _input = Published(initialValue: ud.string(forKey: Core.draftKey(session)) ?? "")
        savedScroll = ud.data(forKey: Core.scrollKey(session)).flatMap { try? JSONDecoder().decode(ChatScrollSnap.self, from: $0) }
        transcriptFile = session == 0 ? transcript : support.appendingPathComponent("transcript-\(session).json")
        questionsURL = session == 0 ? questionsFile : support.appendingPathComponent("questions-\(session).json")
        msgs = ((try? JSONDecoder().decode([Msg.Saved].self, from: Data(contentsOf: transcriptFile)))?.map(Msg.init)) ?? msgs
        if session == 0 && ud.string(forKey: "model") == "gemini-4-neon" {
            ud.set("gemini-4-neon-medium", forKey: "model")
            msgs.append(Msg(.note, "Gemini chat now uses agy, which starts a new conversation. Your earlier Gemini CLI conversation remains available by selecting Gemini CLI."))
            try? FileManager.default.createDirectory(at: transcriptFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(msgs.suffix(300).map(\.saved)).write(to: transcriptFile, options: .atomic)
        }
        let loaded = (try? JSONDecoder().decode([Question].self, from: Data(contentsOf: questionsURL))) ?? []
        _questions = Published(initialValue: loaded)  // not through didSet: loading isn't a change, so a file that didn't decode stays as it was
        launchPending = Set(loaded.filter { $0.sending != nil }.map(\.id))
        context = ud.integer(forKey: meterKeys.context); window = ud.integer(forKey: meterKeys.window)
        DispatchQueue.main.async { [weak self] in self?.resumeTurn() }  // a reply that was running when the app quit
    }
    /// Set when the app quits: its ssh processes end, but their turns go on (chat.py runs each in its own session).
    static var quitting = false
    static var refollowDelay = 2.0  // seconds before following a dropped turn again (tests: 0)
    /// This chat's running turn in UserDefaults, {id, question, watch, checkIn, host}: kept until its reply, so a relaunch follows it.
    var pendingKey: String { session == 0 ? "pendingTurn" : "pendingTurn-\(session)" }
    /// A turn the app gave up on while it still ran on the host: apart from pendingKey, which the next send takes over.
    var lostKey: String { session == 0 ? "lostTurn" : "lostTurn-\(session)" }
    private func savePending(_ r: Run, _ id: String, as key: String? = nil) {
        ud.set(["id": id, "question": r.question, "watch": r.watch, "checkIn": r.checkIn, "host": r.runHost], forKey: key ?? pendingKey)
    }
    /// This chat's context meter in UserDefaults: the main chat keeps the old keys, a second window's chat has its own.
    var meterKeys: (context: String, window: String) { session == 0 ? ("context", "window") : ("context-\(session)", "window-\(session)") }
    /// The host this Chief runs on: the default server (`host`), or `"local"` for a project that needs the Mac.
    @Published var chatHost: String = host { didSet { questionCache = nil } }
    let chromeLook = ChromeLook()
    private(set) var questionsRev = 0
    private(set) var approvalsRev = 0
    private(set) var pucksRev = 0
    var closed = false  // true once closeL1 tears down a second window's Core, so in-flight deliver() callbacks fall back to greenlight
    private var shownCache: [Msg]?
    private var questionCache: [UUID: Question]?
    let persistQ = DispatchQueue(  // internal: a test queues an older write on it
       label: "greenlight.persist", qos: .utility)
    private var transcriptSaveWork: DispatchWorkItem?
    private var questionsSaveWork: DispatchWorkItem?
    private var sentSaveWork: DispatchWorkItem?
    private var draftSaveWork: DispatchWorkItem?
    private var scrollSaveWork: DispatchWorkItem?
    func chief(on h: String) -> String { chatCmdFor(session: session, on: h) }
    var chief: String { chief(on: chatHost) }
    var light: ([String], Bool) -> Void = { delegate.pick($0, open: $1) }  // the hexes a reply is about, lit in this chat's dashboard; true: open the lone one's card
    var browse: (URL) -> Void = { NSWorkspace.shared.open($0) }  // Chief's [open: URL]: a forge page in the default browser
    var openConsole: (String) -> Void = { delegate.toConsole($0) }  // Chief's [console: …]: that terminal tab, in front
    var subs = Set<AnyCancellable>(), mirroring = false
    /// A second window's chat keeps the main one's settings, both ways: Settings (the main chat's) and this chat's own name agree.
    func follow(_ m: Core) {
        func both<T: Equatable>(_ k: ReferenceWritableKeyPath<Core, T>, _ p: KeyPath<Core, Published<T>.Publisher>) {
            self[keyPath: k] = m[keyPath: k]
            // @Published sends before the value lands: the flag, not an equality check, stops the echo
            m[keyPath: p].dropFirst().sink { [weak self] v in guard let self, !self.mirroring else { return }; self.mirroring = true; self[keyPath: k] = v; self.mirroring = false }.store(in: &subs)
            self[keyPath: p].dropFirst().sink { [weak self, weak m] v in guard let self, !self.mirroring else { return }; self.mirroring = true; m?[keyPath: k] = v; self.mirroring = false }.store(in: &subs)
        }
        both(\.model, \.$model); both(\.effort, \.$effort); both(\.modelFallbacks, \.$modelFallbacks); both(\.name, \.$name); both(\.verbose, \.$verbose)
        both(\.liveLine, \.$liveLine); both(\.vim, \.$vim); both(\.vimStart, \.$vimStart); both(\.look, \.$look); both(\.sent, \.$sent)
        both(\.bannerBudget, \.$bannerBudget); both(\.alwaysInterrupt, \.$alwaysInterrupt); both(\.roundTimes, \.$roundTimes)  // a second Center's banners spend the same budget
        both(\.briefsEnabled, \.$briefsEnabled); both(\.speakBriefs, \.$speakBriefs)
        hostMetrics = m.hostMetrics
        $settingsOpen.filter { $0 }.sink { [weak self, weak m] _ in m?.settingsOpen = true; DispatchQueue.main.async { self?.settingsOpen = false } }.store(in: &subs)
    }
    lazy var voice: Voice = { let v = Voice(); v.core = self; return v }()
    lazy var canvas: Canvas = { let c = Canvas(); c.core = self; return c }()  // typed chat's canvas (#208)
    @Published var canvasTick = 0  // the canvas drew, resized or folded: the transcript scrolls to its newest reply
    @Published var attached: [Attached] = []
    var unattach: ((String) -> Void)?  // tells the dashboard to empty that dock slot
    @Published var msgs: [Msg] = [Msg(.note, "Ask me anything about your workspaces.")] {  // init reads the transcript
        didSet {
            shownCache = nil
            questionCache = nil
            saveTranscript()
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
        let url = transcriptFile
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
            try? FileManager.default.createDirectory(at: transcriptFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(latest).write(to: transcriptFile, options: .atomic)
        }
        questionsSaveWork?.cancel(); questionsSaveWork = nil
        if questionsChanged {  // whether or not a save is pending: the queue's last write may be older
            try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            try? JSONEncoder().encode(Self.persisted(questions)).write(to: questionsURL, options: .atomic)
        }
        if let w = sentSaveWork {
            w.cancel(); sentSaveWork = nil
            ud.set(try? JSONEncoder().encode(sent), forKey: "sent")
        }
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
        if input.isEmpty { ud.removeObject(forKey: draftKey) } else { ud.set(input, forKey: draftKey) }
    }
    private func saveDraft() {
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
        if let s = savedScroll, let d = try? JSONEncoder().encode(s) { ud.set(d, forKey: scrollKey) }
        else { ud.removeObject(forKey: scrollKey) }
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
    @Published var reading = 0 { didSet { if reading == 0 { next() } } }  // files being read and checked off the main thread; Send (and a spoken turn) waits for them
    let reader = DispatchQueue(label: "greenlight.attach", qos: .userInitiated)  // one at a time: files land in the order they came
    func attach(_ urls: [URL]) { read { urls.map(chatFile(at:)) } }
    func attach(_ data: Data, name: String) { read { [chatFile(data, name: name)] } }
    private func read(_ work: @escaping () -> [(file: ChatFile?, error: String?)]) {
        reading += 1
        reader.async { [weak self] in let rs = work(); DispatchQueue.main.async { rs.forEach { self?.add($0) }; self?.reading -= 1 } }  // added before the count drops: a turn waiting on it goes then
    }
    private func add(_ r: (file: ChatFile?, error: String?)) {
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
        final class Left { var n = 0, held = 0, late = false }  // n: files still to come (the promise queue's); held: of `reading` (the main thread's)
        let left = Left(), q = OperationQueue()
        q.maxConcurrentOperationCount = 1
        left.n = ps.reduce(0) { $0 + max(1, $1.fileNames.count) }
        left.held = left.n; reading += left.n  // Send waits for them, but not forever: a promise may never be kept
        let release = { [weak self] (k: Int) in let k = min(k, left.held); left.held -= k; self?.reading -= k }
        DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in  // what hasn't come by then is dropped, and said: a turn waiting on it goes without it
            if left.held > 0 { left.late = true; self?.refuse("\(left.held == 1 ? "A dropped file" : "\(left.held) dropped files") didn't arrive in 30 seconds: drop \(left.held == 1 ? "it" : "them") again.") }
            release(left.held)
        }
        for r in ps {
            r.receivePromisedFiles(atDestination: dir, options: [:], operationQueue: q) { [weak self] url, err in
                let got = err == nil ? chatFile(at: url) : (nil, "A dropped file couldn't be received.")
                left.n -= 1
                if left.n <= 0 { try? FileManager.default.removeItem(at: dir) } else { try? FileManager.default.removeItem(at: url) }
                DispatchQueue.main.async { if !left.late { self?.add(got) }; release(1) }  // a late one would ride with something said after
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
    @Published var input = "" { didSet { if !recalling { hp = -1; saveDraft() } } }  // typing over a recalled prompt makes it the draft
    // ponytail: newest first in UserDefaults, 500 kept; this Mac only
    @Published var sent = (try? JSONDecoder().decode([Sent].self, from: ud.data(forKey: "sent") ?? Data())) ?? [] {
        didSet {
            if unittest { ud.set(try? JSONEncoder().encode(sent), forKey: "sent"); return }
            sentSaveWork?.cancel()
            let w = DispatchWorkItem { [weak self] in
                guard let self else { return }
                self.sentSaveWork = nil
                let snapshot = self.sent
                self.persistQ.async {
                    if let d = try? JSONEncoder().encode(snapshot) {
                        DispatchQueue.main.async { ud.set(d, forKey: "sent") }
                    }
                }
            }
            sentSaveWork = w
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: w)
        }
    }
    @Published var hp = -1  // ↑ position in `sent`; -1 = the draft
    @Published var hq: String?  // the ⌃R query; nil = closed
    @Published var hsel = 0
    var hsaved = "", recalling = false, toEnd = false  // toEnd: the key monitor puts the caret at the end after this key
    /// Typed UserDefaults keys for model/effort/fallback slots (avoids stringly-typed duplication across the 4 selectors).
    enum ModelPrefKey {
        case chat, design, termName, next
        var modelKey: String {
            switch self {
            case .chat: return "model"
            case .design: return "designModel"
            case .termName: return "termNameModel"
            case .next: return "nextModel"
            }
        }
        var effortKey: String {
            switch self {
            case .chat: return "effort"
            case .design: return "designEffort"
            case .termName: return "termNameEffort"
            case .next: return "nextEffort"
            }
        }
        var fallbacksKey: String {
            switch self {
            case .chat: return "modelFallbacks"
            case .design: return "designFallbacks"
            case .termName: return "termNameFallbacks"
            case .next: return "nextFallbacks"
            }
        }
        var tier: ModelTier { self == .chat ? .capable : .fast }
        var allowedHarnesses: Set<String>? { self == .chat ? nil : writerHarnesses }
    }

    private func didChangeModelSlot(_ slot: ModelPrefKey, oldValue: String, newValue: String, effort: String, fallbacks: ReferenceWritableKeyPath<Core, [ModelFallback]?>) {
        ud.set(newValue, forKey: slot.modelKey)
        let current = self[keyPath: fallbacks]
        if let updated = updatingFallbacksAfterPrimaryChange(oldPrimary: oldValue, oldEffort: effort, newPrimary: newValue, saved: current),
           updated != current {
            self[keyPath: fallbacks] = updated
        }
    }

    @Published var model = savedModel(ModelPrefKey.chat.modelKey, fallback: "claude-opus-5-5") {
        didSet {
            didChangeModelSlot(.chat, oldValue: oldValue, newValue: model, effort: effort, fallbacks: \.modelFallbacks)
            if harnessOf(model) != harnessOf(oldValue) {
                if !isClaude {
                    expireApprovals(as: "expired_harness", save: false, only: { card in
                        card.approvals.contains { $0.needsClaude && $0.engine == nil }
                    })
                }
                approvalsRev &+= 1  // the issuing provider may now be selected
                msgs.append(Msg(.note, "\(modelName) will continue with recent exchanges from this chat."))
                context = 0; window = 0; run?.meterStale = true  // the meter was the other harness's: tokens only until this one reports
                if run == nil && !hasPendingApproval { next() }
            }
        }
    }
    @Published var effort = ud.string(forKey: ModelPrefKey.chat.effortKey) ?? "medium" { didSet { ud.set(effort, forKey: ModelPrefKey.chat.effortKey) } }
    @Published var modelFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.chat.fallbacksKey) {
        didSet { persistModelFallbacks(modelFallbacks, forKey: ModelPrefKey.chat.fallbacksKey) }
    }
    // The agent that designs dashboard pages and puck widgets: a Claude model, or a Gemini one through agy.
    @Published var designModel = savedModel(ModelPrefKey.design.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.design, oldValue: oldValue, newValue: designModel, effort: designEffort, fallbacks: \.designFallbacks) }
    }
    @Published var designEffort = ud.string(forKey: ModelPrefKey.design.effortKey) ?? "low" { didSet { ud.set(designEffort, forKey: ModelPrefKey.design.effortKey) } }
    @Published var designFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.design.fallbacksKey) {
        didSet { persistModelFallbacks(designFallbacks, forKey: ModelPrefKey.design.fallbacksKey) }
    }
    /// The terminal's tab names: written by this model once a tab's output settles, unless you named it.
    @Published var termNameModel = savedModel(ModelPrefKey.termName.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.termName, oldValue: oldValue, newValue: termNameModel, effort: termNameEffort, fallbacks: \.termNameFallbacks) }
    }
    @Published var termNameEffort = ud.string(forKey: ModelPrefKey.termName.effortKey) ?? "low" { didSet { ud.set(termNameEffort, forKey: ModelPrefKey.termName.effortKey) } }
    @Published var termNameFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.termName.fallbacksKey) {
        didSet { persistModelFallbacks(termNameFallbacks, forKey: ModelPrefKey.termName.fallbacksKey) }
    }
    /// Starred model + effort pairs, shared by every Settings model selector.
    @Published var modelFavorites = savedModelFavorites() {
        didSet { if let data = try? JSONEncoder().encode(modelFavorites) { ud.set(data, forKey: "modelFavorites") } }
    }
    @Published var termAutoName = ud.object(forKey: "termAutoName") as? Bool ?? true { didSet { ud.set(termAutoName, forKey: "termAutoName") } }
    // The agent that writes the hover card's next step (dash.py suggest), ahead of time for every puck whose state moved.
    @Published var nextModel = savedModel(ModelPrefKey.next.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.next, oldValue: oldValue, newValue: nextModel, effort: nextEffort, fallbacks: \.nextFallbacks) }
    }
    @Published var nextEffort = ud.string(forKey: ModelPrefKey.next.effortKey) ?? "low" { didSet { ud.set(nextEffort, forKey: ModelPrefKey.next.effortKey) } }
    @Published var nextFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.next.fallbacksKey) {
        didSet { persistModelFallbacks(nextFallbacks, forKey: ModelPrefKey.next.fallbacksKey) }
    }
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

    /// Providers currently flagged at 100% in usage.py's snapshot or cooling down after a local limit error (for desktop helpers).
    @Published var usageSnapshot: [[String: Any]]?  // published: Settings' Subscriptions box lists each login's usage from it and redraws as it arrives
    private var usageSnapshotSig = ""
    var localLimitUntil = [String: Date]()
    func updateUsageCaps(_ usage: [[String: Any]]?) {
        let sig: String
        if let usage, JSONSerialization.isValidJSONObject(usage),
           let data = try? JSONSerialization.data(withJSONObject: usage, options: [.sortedKeys]),
           let s = String(data: data, encoding: .utf8) {
            sig = s
        } else {
            sig = usage == nil ? "nil" : UUID().uuidString
        }
        guard sig != usageSnapshotSig else { return }
        usageSnapshotSig = sig
        usageSnapshot = usage
    }
    /// Live host resource readings keyed by host name (`"local"` or SSH host), from dash.py / term_bridge.py.
    @Published var hostMetrics: [String: HostMetricsSnapshot] = [:]
    func updateHostMetrics(_ raw: Any?, defaultHost: String = host) {
        let parsed = parseHostMetricsMap(raw, defaultHost: defaultHost)
        guard !parsed.isEmpty else { return }
        var next = hostMetrics
        var changed = false
        for (k, v) in parsed {
            if let old = next[k], old.sameReadings(as: v) { continue }
            next[k] = v
            changed = true
        }
        if changed { hostMetrics = next }
    }
    func isLocallyCapped(_ harness: String, model: String? = nil, now: Date = Date()) -> Bool {
        if let until = localLimitUntil[harness], until > now { return true }
        if let model, let until = localLimitUntil["\(harness):\(model)"], until > now { return true }
        // agy's `pools` (usage.view) carry each pool's family, so a known model's caps are read per model, as harness_limits
        // does; the harness-wide check covers a model-less pick, other harnesses and older backends
        let t = now.timeIntervalSince1970
        let pooled = model != nil && (usageSnapshot?.contains { $0["id"] as? String == harness && $0["pools"] != nil } ?? false)
        return (!pooled && cappedHarnessesFromUsage(usageSnapshot, now: t).contains(harness))
            || usageCapsModel(usageSnapshot, harness: harness, model: model, now: t)
    }
    func recordLocalLimit(_ harness: String, model: String? = nil, now: Date = Date()) {
        localLimitUntil = localLimitUntil.filter { $0.value > now }
        localLimitUntil[model.map { "\(harness):\($0)" } ?? harness] = now.addingTimeInterval(300)
    }
    @Published var designParallel = ud.object(forKey: "designParallel") as? Int ?? 3 { didSet { ud.set(designParallel, forKey: "designParallel") } }
    @Published var context = 0 { didSet { ud.set(context, forKey: meterKeys.context) } }  // init reads this chat's
    @Published var window = 0 { didSet { ud.set(window, forKey: meterKeys.window) } }  // 0: unknown, the meter shows tokens only
    @Published var tps = 0.0
    @Published var outTok = 0  // this run's output tokens, for the live line
    @Published var liveLine = ud.object(forKey: "liveLine") as? Bool ?? true { didSet { ud.set(liveLine, forKey: "liveLine") } }
    /// Verbose activity: the chat's live log (Feed). Off: the concise view, and chat.py sends no more than it used to.
    @Published var verbose = ud.bool(forKey: "verboseActivity") {
        didSet { ud.set(verbose, forKey: "verboseActivity"); if !verbose { feed.clear() }; fedFrom = nil }
    }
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
    static let doneCap = 12, doneMore = "- (more buttons before these, not listed)"
    private func keepDone(_ all: [String]) {
        doneSince = all.count <= Core.doneCap ? all : [Core.doneMore] + all.filter { $0 != Core.doneMore }.suffix(Core.doneCap - 1)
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
            + "Then carry on to the next workspace blocked on the user, as you were; if none is left, say so."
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
    @Published var name = ud.string(forKey: "name") ?? "Greenlight" { didSet { ud.set(name, forKey: "name"); chromeLook.name = name } }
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
        }
    }
    @Published var inboxOpen = false {
        didSet {
            if !inboxOpen { inboxConfirm = false; inboxShowAll = false; inboxShowAutoCleared = false }
            else if !oldValue, let q = inboxFocus { recordPingOpen(q, via: "inbox") }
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
    @Published var engine = ud.string(forKey: "engine") ?? "apple" { didSet { ud.set(engine, forKey: "engine") } }
    @Published var voiceMods = ud.object(forKey: "voiceMods") as? Int ?? (controlKey | optionKey) { didSet { ud.set(voiceMods, forKey: "voiceMods") } }
    @Published var voiceCode = ud.object(forKey: "voiceCode") as? Int ?? kVK_ANSI_V { didSet { ud.set(voiceCode, forKey: "voiceCode") } }
    @Published var voiceKey = ud.string(forKey: "voiceKey") ?? "V" { didSet { ud.set(voiceKey, forKey: "voiceKey") } }
    @Published var recording: Date?
    @Published var transcribing = false
    @Published var levels = [Float](repeating: 0, count: 28)  // recent mic levels 0...1, newest last
    @Published var settingsOpen = false
    @Published var settingsTab = "General"
    // Settings' own light/dark toggle is gone: appearance is one setting for every window (§2.2).
    @Published var settingsRepo = ""  // the hover card's "Edit <repo>'s prompt…": Repositories opens on it
    @Published var orbsHidden = ud.bool(forKey: "orbsHidden") { didSet { ud.set(orbsHidden, forKey: "orbsHidden") } }
    @Published var quiet = ud.bool(forKey: "quiet") { didSet { ud.set(quiet, forKey: "quiet") } }  // the glance's Quiet: no banners; questions still wait in the inbox
    // MARK: away hours (#643, app-only)
    /// --uitest/--unittest pin midday so banner tests never land in the real away window; tests move it to the hour they need.
    static let defaultAwayClock: () -> Date = (uitest || unittest)
        ? { Calendar.current.date(bySettingHour: 12, minute: 0, second: 0, of: Date()) ?? Date() } : { Date() }
    var awayClock: () -> Date = Core.defaultAwayClock
    var awayCalendar: Calendar = .autoupdatingCurrent  // follows a time zone change, as "local time on this Mac" says
    @Published var awayHoursEnabled = ud.object(forKey: AwayHours.enabledKey) as? Bool ?? true {
        didSet { ud.set(awayHoursEnabled, forKey: AwayHours.enabledKey); flushAwayHeld() }
    }
    @Published var awayStartMinutes = (ud.object(forKey: AwayHours.startKey) as? Int).map(AwayHours.clampMinutes) ?? AwayHours.defaultStartMinutes {
        didSet {
            let clamped = AwayHours.clampMinutes(awayStartMinutes)
            if awayStartMinutes != clamped { awayStartMinutes = clamped }  // an assignment inside didSet doesn't run it again: save here
            ud.set(clamped, forKey: AwayHours.startKey); flushAwayHeld()
        }
    }
    @Published var awayEndMinutes = (ud.object(forKey: AwayHours.endKey) as? Int).map(AwayHours.clampMinutes) ?? AwayHours.defaultEndMinutes {
        didSet {
            let clamped = AwayHours.clampMinutes(awayEndMinutes)
            if awayEndMinutes != clamped { awayEndMinutes = clamped }  // an assignment inside didSet doesn't run it again: save here
            ud.set(clamped, forKey: AwayHours.endKey); flushAwayHeld()
        }
    }
    @Published var awayInterruptKinds = AwayHours.savedKinds() {
        didSet {
            let norm = AwayHours.normalizeKinds(awayInterruptKinds)
            if awayInterruptKinds != norm { awayInterruptKinds = norm }
            ud.set(norm, forKey: AwayHours.interruptKey); flushAwayHeld()  // a kind that interrupts now lets its held ones go
        }
    }
    var awayHoursConfig: AwayHours { AwayHours.load(from: ud) }
    private var heldBanners: [HeldBanner] = []
    /// An answer on its way (#643): the question's held banner, if away hours held it, and how a resolve or a newer ping closed it
    /// meanwhile. A delivery that fails (answerBack) reopens it, held with that banner, or leaves it closed; one that lands settles it.
    private var answersSending: [UUID: (banner: HeldBanner?, closed: String?, at: Int)] = [:], answerSeq = 0  // at: answerSeq, not a clock
    private func settleAnswer(_ id: UUID) { answersSending.removeValue(forKey: id); unmarkSending(id) }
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
        var out = ""
        _ = ssh("\(pyCmd(on: h))/decisions.py list --open --json", on: h, onLine: { out += $0 + "\n" }, onExit: { [weak self] rc in
            guard let self else { return }
            self.reconciling.subtract(ids)
            guard rc == 0, let recs = out.data(using: .utf8).flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [[String: Any]] }) else {
                let wait = min(600, (self.reconcileBackoff[hostNorm(h)] ?? 30) * 2)
                self.reconcileBackoff[hostNorm(h)] = wait
                return self.retryReconcile(on: h, after: wait)
            }
            self.reconcileBackoff[hostNorm(h)] = nil
            self.reopenUnsent(Set(ids), open: recs, on: h)
        })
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
        }
    }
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
    private func outboxCaughtUp(_ h: String) -> Bool {
        let k = hostNorm(h), now = Self.outboxNow()
        if let r = outboxStarted[k] { return now.timeIntervalSince(max(r, outboxWokeAt ?? r)) >= Self.outboxGrace }
        return now.timeIntervalSince(outboxDown[k] ?? outboxSince) >= Self.outboxGiveUp
    }
    @Published var menuClick = ud.string(forKey: "menuClick") ?? "glance" { didSet { ud.set(menuClick, forKey: "menuClick") } }  // menuClickTarget: glance | window
    @Published var termOpens = ud.string(forKey: "termOpens") ?? "pipe" { didSet { ud.set(termOpens, forKey: "termOpens") } }  // the app opens to: greenlight | basement | pipe (New windows: the Pipe)
    /// The orb's ride between floors, in seconds; 0: a cut. Was the "animations" on/off.
    @Published var rideTime = storedSeconds("rideTime") ?? (ud.object(forKey: "animations") as? Bool == false ? 0 : 0.6) { didSet { ud.set(rideTime, forKey: "rideTime") } }
    @Published var localName = ud.string(forKey: "localName") ?? "" { didSet { ud.set(localName, forKey: "localName") } }  // empty: this Mac's hostname
    var localShown: String { localName.trimmingCharacters(in: .whitespaces).isEmpty ? localDefault : localName.trimmingCharacters(in: .whitespaces) }
    // Settings › Hosts: where greenlight runs. The globals host/greenlightHome/greenlightCode read these at launch, so a change asks for a relaunch.
    @Published var runHost = ud.string(forKey: "host") ?? "local" { didSet { ud.set(runHost, forKey: "host"); hostCheck = "" } }
    @Published var runHome = ud.string(forKey: "greenlightHome") ?? "" { didSet { runHome.isEmpty ? ud.removeObject(forKey: "greenlightHome") : ud.set(runHome, forKey: "greenlightHome"); hostCheck = "" } }  // empty: ~/.greenlight
    @Published var runCode = ud.string(forKey: "greenlightCode") ?? "" { didSet { runCode.isEmpty ? ud.removeObject(forKey: "greenlightCode") : ud.set(runCode, forKey: "greenlightCode"); hostCheck = "" } }  // empty: ~/.claude/skills/greenlight
    @Published var hostCheck = ""
    var hostPending: Bool { ProcessInfo.processInfo.environment["GREENLIGHT_HOST"] == nil && runHost != host
        || (runHome.isEmpty ? "~/.greenlight" : runHome) != greenlightHome || (runCode.isEmpty ? "~/.claude/skills/greenlight" : runCode) != greenlightCode }
    /// Test: ssh in (or a shell here) and look for greenlight.py and python3 at the settings' paths.
    func testHost() {
        let h = runHost, code = runCode.isEmpty ? "~/.claude/skills/greenlight" : runCode
        var out = ""
        hostCheck = "Checking \(h)…"
        ssh("command -v python3 >/dev/null || { echo nopy; exit 3; }; test -f \(shellPath(code))/scripts/greenlight.py && echo ok", on: h, onLine: { out = $0 }) { [weak self] rc in
            self?.hostCheck = out == "ok" ? "✓ \(h) is ready: greenlight is at \(code)." : out == "nopy" ? "✗ \(h) has no python3."
                : rc == 255 || rc == -1 ? "✗ Can't reach \(h) over ssh (BatchMode: it needs key auth)." : "✗ \(h) has no \(code)/scripts/greenlight.py. Clone the repo there."
        }
    }
    func relaunch() {
        let p = Process(); p.executableURL = URL(fileURLWithPath: "/bin/sh"); p.arguments = ["-c", "sleep 1; open \"$0\"", Bundle.main.bundlePath]
        try? p.run(); NSApp.terminate(nil)
    }
    @Published var sidebarSlide = storedSeconds("sidebarSlide") ?? 0.25 { didSet { ud.set(sidebarSlide, forKey: "sidebarSlide") } }  // seconds; 0: no slide
    // (The orb's up-face choice, Matte or Traffic light, is retired with those faces: §8.4.)
    @Published var dockIcon = { () -> String in  // Default or Debug (the same icon, its light grey); a stored Orb/MergeLight/ThreeFloors falls back
        let v = ud.string(forKey: "dockIcon") ?? ""
        return ["Default", "Debug"].contains(v) ? v : devDir == nil ? "Default" : "Debug"  // a dev copy starts on Debug
    }() { didSet { ud.set(dockIcon, forKey: "dockIcon"); showDockIcon() } }
    func showDockIcon() { NSApp.applicationIconImage = Bundle.main.image(forResource: dockIcon == "Debug" ? "GreenlightDebug" : "Greenlight") }  // the running app's Dock tile; Finder shows the bundle's
    @Published var vim = ud.bool(forKey: "vim") { didSet { ud.set(vim, forKey: "vim"); vimKeys.mode = vimStart } }
    @Published var vimStart = ud.string(forKey: "vimStart") ?? "insert" { didSet { ud.set(vimStart, forKey: "vimStart") } }
    @Published var vimMode = ud.string(forKey: "vimStart") ?? "insert"
    lazy var vimKeys: Vim = {
        let v = Vim()
        v.mode = vimMode
        v.onMode = { [weak self] in self?.vimMode = $0 }
        return v
    }()
    @Published var look = 0 { didSet { chromeLook.look = look } }  // bumped on any theme/font change so every view re-renders

    func restyle(_ change: () -> Void) {
        change()
        ud.set(darkTheme.name, forKey: "darkTheme"); ud.set(lightTheme.name, forKey: "lightTheme"); ud.set(accentName, forKey: "accentName")
        ud.set(chatFont, forKey: "chatFont"); ud.set(codeFont, forKey: "codeFont"); ud.set(fontSize, forKey: "fontSize")
        look += 1
    }

    var modelSources = [String: String]()
    @Published var availableModels: [(String, String)] = models
    @Published var modelDiscovery = ModelDiscovery.idle
    func loadModels() {
        guard modelDiscovery == .idle || modelDiscovery == .failed else { return }
        modelDiscovery = .loading
        var out = ""
        ssh("\(py)/harness.py models", onLine: { out += $0 }, onExit: { [weak self] code in
            let parsed: [(String, String)]
            let sources: [String: String]
            if code == 0, let data = out.data(using: .utf8),
               let rows = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] {
                sources = rows.reduce(into: [:]) { map, row in
                    if let id = row["id"] as? String { map[id] = row["source"] as? String }
                }
                parsed = rows.compactMap { r in
                    guard let id = r["id"] as? String, !id.isEmpty, let name = r["name"] as? String, !name.isEmpty else { return nil }
                    return (name, id)
                }
            } else {
                sources = [:]
                parsed = []
            }
            DispatchQueue.main.async {
                guard let self else { return }
                self.modelDiscovery = parsed.isEmpty ? .failed : .loaded
                if !parsed.isEmpty {
                    self.modelSources = sources
                    self.availableModels = parsed
                }
            }
        })
    }

    var modelName: String { availableModels.first { $0.1 == model }?.0 ?? models.first { $0.1 == model }?.0 ?? model }
    var recorder: Dictation?
    var shortcut: String { shortcutName(voiceMods, voiceKey) }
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
            guard let path = p["path"] as? String, path.range(of: #"^/[\w./@+-]{1,300}$"#, options: .regularExpression) != nil, !path.contains("..") else { return }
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
    var onAnswer: (_ q: Question, _ text: String, _ state: String, _ why: String?) -> Void = { _, _, _, _ in }  // App: the dashboard's mc.answerState
    // Empty: the bundled dashboard.html.
    @Published var customPage = false  // Settings' Source is Custom while its location field is still empty
    @Published var fluidURL = ud.string(forKey: "customPageURL") ?? "" { didSet { ud.set(fluidURL, forKey: "customPageURL") } }
    var proc: Process?
    // The greenlight automation's interval in minutes (0 = off). It lives in greenlightHome/automations.json; this is the last value read.
    @Published var greenlightEvery = ud.object(forKey: "greenlightEvery") as? Int ?? 30
    @Published var greenlightEveryNote = ""

    func loadGreenlightEvery() {
        var line = ""
        greenlightEveryLoading = true
        ssh("\(py)/auto.py show greenlight", onLine: { line += $0 }, onExit: { [weak self] code in
            let a = (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any]
            let m = (a?["schedule"] as? String).flatMap { $0.hasPrefix("*/") ? Int($0.dropFirst(2).prefix { $0.isNumber }) : nil }
            DispatchQueue.main.async {
                guard let self else { return }
                self.greenlightEveryLoading = false
                guard code == 0, let a else { self.greenlightEveryNote = "Couldn't read the schedule from \(host)."; return }
                self.greenlightEvery = (a["enabled"] as? Bool ?? true) ? m ?? self.greenlightEvery : 0
                self.greenlightEveryNote = ""
                ud.set(self.greenlightEvery, forKey: "greenlightEvery")
            }
        })
    }

    // Settings › Autonomy: autonomy.py on the host owns it (autonomy.json); this is the last report read
    @Published var autonomy: AutonomyReport?
    @Published var autonomyNote = ""
    @Published var barHelpOpen = false  // Settings › Autonomy › Full send answers: the (?) popover
    @Published var barDraftRepo = ""    // ...its add row's scope: "" all repos / all questions
    @Published var barDraftKind = ""
    func loadAutonomy() {
        var out = ""
        ssh("\(py)/autonomy.py settings --json", onLine: { out += $0 }, onExit: { [weak self] code in
            guard let self else { return }
            if code == 0, let r = try? JSONDecoder().decode(AutonomyReport.self, from: Data(out.utf8)) {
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
        })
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
        ssh("\(py)/autonomy.py set \(args.map(shellQuote).joined(separator: " "))", onExit: { [weak self] code in
            if code != 0 { self?.autonomyNote = "Couldn't save that on \(host)." }
            self?.loadAutonomy()
        })
    }
    func undoAudit(_ id: String, on h: String = host) {  // on the host whose autonomy.py answered it
        ssh("\(pyCmd(on: h))/autonomy.py undo \(shellQuote(id))", on: h, onExit: { [weak self] code in
            guard let self else { return }
            if code != 0 { self.autonomyNote = "Couldn't ask again on \(hostDisplayName(h))." }
            else {
                for i in self.questions.indices where self.questions[i].auto == id {
                    self.questions[i].auto = nil
                    let prev = (self.questions[i].answer ?? "").replacingOccurrences(of: "Auto: ", with: "").replacingOccurrences(of: "Deadline: ", with: "")
                    self.questions[i].answer = "Reconsidering: " + prev
                }
            }
            self.loadAutonomy()
        })
    }

    func setGreenlightEvery(_ m: Int) {
        greenlightEvery = m
        ud.set(m, forKey: "greenlightEvery")
        ssh("\(py)/auto.py edit greenlight " + (m == 0 ? "--disabled" : "--enabled --schedule '*/\(m) * * * *'"),
            onExit: { [weak self] code in DispatchQueue.main.async { self?.greenlightEveryNote = code == 0 ? "" : "Couldn't save the schedule on \(host)." } })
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
        if host != "local" { ssh("\(pyCmd(on: "local"))/dash.py fullsend config\(args)", on: "local") }
        if let first = fsSaves.enqueue(args) { fullSendSave(first) }
    }
    private func fullSendSave(_ args: String) {
        fullSendRun(args, version: -1) { [weak self] in
            guard let self else { return }
            if let next = self.fsSaves.finished() { self.fullSendSave(next) } else { self.fullSendConfig() }
        }
    }
    private func fullSendRun(_ args: String, version: Int, finished: (() -> Void)? = nil) {
        var out = ""
        ssh("\(py)/dash.py fullsend config\(args)", onLine: { out += $0 }, onExit: { [weak self] _ in
            guard let self else { return }
            defer { finished?() }
            guard let a = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] else {
                self.fsNote = "Couldn't reach dash.py on \(host)."; return
            }
            if (a["ok"] as? Bool) == false { self.fsNote = a["error"] as? String ?? "Couldn't save the full-send model."; return }
            if args.isEmpty { self.fsNote = "" }
            guard version == self.fsVersion else { return }  // a save: the read after the queue shows what stuck; a stale read: dropped
            if let m = a["model"] as? String { self.fsModel = m }
            if let e = a["effort"] as? String { self.fsEffort = e }
        })
    }
    /// The TypeSafe key goes to decide.py on greenlight's host (its secrets file, 0600) over stdin: never on a command line.
    func setSystemOneKey(_ v: String) { systemOne(v.isEmpty ? "key --clear" : "key", stdin: v) }
    func systemOne(_ cmd: String, stdin: String = "", readConfig: Bool = false, finished: (() -> Void)? = nil) {
        var out = ""
        let version = s1Version
        s1Pending += 1
        s1Loading = true
        ssh("\(py)/decide.py \(cmd)", stdin: stdin, onLine: { out += $0 }, onExit: { [weak self] code in
            guard let self else { return }
            self.s1Pending -= 1
            self.s1Loading = self.s1Pending > 0
            defer { finished?() }
            guard code == 0, let a = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] else {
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
        })
    }
    /// `decide.py test`: each model in the chain asked a question with a known answer; the result in a line.
    func testSystemOne() {
        var out = ""
        s1Test = "Asking…"
        ssh("\(py)/decide.py test", onLine: { out += $0 }, onExit: { [weak self] _ in
            let a = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any]
            let rows = a?["results"] as? [[String: Any]] ?? []
            self?.s1Test = a == nil ? "✗ No answer from decide.py on \(host)." : rows.isEmpty ? "Off: nothing to ask. Greenlight's own patterns decide."
                : rows.map { r in
                    let p = (r["provider"] as? String ?? "?").capitalized, ms = r["ms"] as? Int ?? 0
                    return r["ok"] as? Bool == true ? "✓ \(p) answered in \(ms) ms" : "✗ \(p): \((r["error"] as? String).map { String($0.prefix(120)) } ?? "wrong answers")"
                }.joined(separator: " · ")
        })
    }

    var isClaude: Bool { harnessOf(model) == "claude" }
    var supportsEffort: Bool { modelSupportsEffort(model) }
    /// All unanswered questions, including board-only pings shown on a workspace's card/hex.
    var openQuestions: [Question] { questions.filter { $0.answer == nil } }
    /// Unanswered questions that belong in the bell inbox, glance count, and Decision Queue (excludes board-only pings).
    var waiting: [Question] { questions.filter { $0.answer == nil && $0.inQueue } }
    /// This chat's open question for a typed reply: the newest reply with choices on the chat's host.
    var openChatQuestion: Question? { openQuestions.last { !$0.ping && sameHost($0.host ?? chatHost, chatHost) } }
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

    /// Answers only the selected inbox question (chip, reply field, banner reply or chat chip).
    /// `replyTo`: when an L1 window (or a banner routed to one) answers an outbox ping held by `greenlight`, its chat note/turn goes to that window's Chief.
    func answer(_ q: Question, _ text: String, send doSend: Bool = true, replyTo targetCore: Core? = nil) {
        onActive()
        let same = questions.filter { !$0.ping && $0.answer == nil && $0.text == q.text && sameHost(askedOn($0), askedOn(q)) }
        let number = (same.firstIndex { $0.id == q.id } ?? 0) + 1
        for i in questions.indices where questions[i].id == q.id && questions[i].answer == nil {
            if q.ping && (doSend || text != "(dismissed)") { questions[i].sending = PendingAnswer(since: Date(), heldAt: questions[i].awayHeldAt) }  // a quit mid-send reconciles
            questions[i].answer = text
            questions[i].awayHeldAt = nil
        }
        retractBanners([bannerKey(for: q)])
        if replyingTo == q.id { replyingTo = nil; replyText = "" }
        if q.answer == nil && (doSend || text != "(dismissed)") {  // a ✕ never sends, so never comes back
            answerSeq += 1
            answersSending[q.id] = (heldBanners.first { $0.questionID == q.id }, nil, answerSeq)
            if answersSending.count > 20,  // a lost turn's or a queued one Clear kept: the oldest goes, never this one
               let oldest = answersSending.filter({ $0.key != q.id }).min(by: { $0.value.at < $1.value.at })?.key {
                answersSending.removeValue(forKey: oldest)  // its saved mark stays: unconfirmed, a relaunch reconciles it if this run never hears back
            }
        }
        // a ping's reply (or its follow-up Options reply) goes to the Chief on the host that asked: its decisions.jsonl holds the question and its board the workspace
        let chatTarget = targetCore.flatMap { ($0 !== self && !$0.closed) ? $0 : nil }
        if doSend {
            let tag = q.decisionID.map { "@\($0)" } ?? ""
            let prefix = q.ping ? "(Replying to your question: " : "(Replying to your chat question #\(number)\(tag): "
            let msg = "\(prefix)\"\(q.text)\")\n\(text)", on = q.host ?? (q.ping ? host : nil)
            onAnswer(q, text, "sending", nil)
            if q.ping && !selftest { return deliver(q, text, msg, on: on ?? host, replyTo: chatTarget) }
            (chatTarget ?? self).send(msg, shown: text, on: on, answering: Answering(q: q, text: text, owner: chatTarget == nil ? nil : self))
        }
        if !doSend && text == "(dismissed)" && !selftest { dismissOn([q]) }  // the ✕: autonomy.py's gate counts it against its kind
    }
    /// A ping's answer is recorded by the host that asked before anything else (decisions.py deliver, about a second, never behind a
    /// running turn): one the tick carries out starts there now with no Chief turn; Chief still gets a typed reply, or a kind only it
    /// acts on. One that didn't land, or whose question no longer stands, comes back to answer again with the reason.
    private func deliver(_ q: Question, _ text: String, _ msg: String, on h: String, replyTo chatTarget: Core? = nil) {
        var out = ""
        _ = ssh("\(pyCmd(on: h))/decisions.py answer", on: h, stdin: msg, onLine: { out += $0 }, onExit: { [weak self, weak chatTarget] rc in
            guard let self else { return }
            let r = out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
            let sink = chatTarget.flatMap { $0.closed ? nil : $0 } ?? self
            switch rc == 0 ? r["did"] as? String : nil {
            case "tick":
                sink.msgs.append(Msg(.you, text)); sink.msgs.append(Msg(.note, r["said"] as? String ?? "Sent."))
                self.answerLanded(q, text, r["agent"] as? Bool == true ? "sent" : "done")
            case "chief":  // recorded (an id), or Chief's turn records it: Sent once it has; its turn's end is the last word
                if r["id"] != nil { self.onAnswer(q, text, "sent", nil) }
                sink.send(msg, shown: text, on: h, answering: Answering(q: q, text: text, recorded: r["id"] != nil, owner: sink === self ? nil : self))
            case "stale":  // closed or answered otherwise there: it stays closed here too; the dashboard offers a question written for now
                let closed = self.answersSending.removeValue(forKey: q.id)?.closed  // superseded here first: that stands over a later resolve's reason
                self.unmarkSending(q.id)
                for i in self.questions.indices where self.questions[i].id == q.id { self.questions[i].answer = closed ?? "(resolved: \(r["why"] as? String ?? "changed"))" }
                self.onAnswer(q, text, "stale", r["why"] as? String ?? "the question changed")
            default: self.answerBack(q, text, "failed", r["why"] as? String ?? "\(hostDisplayName(h)) didn't answer (exit \(rc))")
            }
        })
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
        }
        if let b = held?.banner, q.awayHeldAt != nil, !heldBanners.contains(where: { $0.questionID == q.id }) { heldBanners.append(b) }  // its own banner, not a rebuild
        onAnswer(q, text, state, why)
    }
    private func dismissal(_ q: Question, _ reason: String = "dismissed", ordinal: Bool = false) -> [String: Any] {
        let same = questions.filter { !$0.ping && ($0.answer == nil || $0.id == q.id) && $0.text == q.text && sameHost(askedOn($0), askedOn(q)) }
        let number = ordinal ? (same.firstIndex { $0.id == q.id } ?? 0) + 1 : 0
        return ["text": q.text, "key": q.key as Any? ?? NSNull(), "ping": q.ping, "chat": session == 0 ? "" : "chat-\(session)", "reason": reason,
                "decision_id": q.decisionID as Any? ?? NSNull(), "ordinal": number]
    }
    /// The inbox's Clear all: dismisses every waiting question currently shown in the inbox without sending (never silently clearing hidden other-project questions).
    func clearInbox() {
        let w = inboxWaiting, ids = Set(w.map(\.id))
        retractBanners(w.map { bannerKey(for: $0) })
        questions = questions.map { var q = $0; if ids.contains(q.id) { q.answer = "(dismissed)"; q.awayHeldAt = nil }; return q }  // one write, not one per question
        replyingTo = nil; replyText = ""; inboxConfirm = false; inboxPick = nil
        if !selftest { dismissOn(w, "cleared") }
    }
    /// Tells each asking host's decisions.jsonl which of its questions were dismissed (a ping from this Mac's outbox closes here).
    func dismissOn(_ qs: [Question], _ reason: String = "dismissed") {
        for (h, g) in Dictionary(grouping: qs, by: { hostNorm(askedOn($0)) }) {
            guard let d = try? JSONSerialization.data(withJSONObject: g.map { dismissal($0, reason, ordinal: qs.count == 1) }) else { continue }
            ssh("\(pyCmd(on: h))/decisions.py dismiss", on: h, stdin: String(decoding: d, as: UTF8.self))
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

    /// Re-opens a question that was auto-cleared (`(resolved: ...)`), putting it back in the inbox without re-popping a banner.
    func reopenResolved(_ q: Question) {
        guard let i = questions.firstIndex(where: { $0.id == q.id }),
              questions[i].answer?.hasPrefix("(resolved:") == true else { return }
        var reopened = questions[i]
        reopened.answer = nil
        reopened.deferredToRound = true
        questions[i] = reopened
        inboxPick = reopened.id
    }

    /// autonomy.py's anti-slop gate for a question nobody asked for (the idle check-in, the watch): may it interrupt now?
    /// Only a clear "held" stops it: a host that can't say (ssh down, a checkout without autonomy.py) lets it through.
    func gate(_ kind: String, text: String, _ go: @escaping (Bool, String) -> Void) {
        var out = ""
        ssh("\(py)/autonomy.py gate --kind \(shellQuote(kind)) \(shellQuote(text))", onLine: { out += $0 }, onExit: { [weak self] code in
            let j = out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let held = code == 1 && ((j?["ok"] as? Bool).map { !$0 } ?? out.contains("\"ok\": false"))
            if held, let self { self.log(.chief, self.name, .status, "\(kind) held by the ping gate: \(out)") }
            go(!held, normalizeDelivery(j?["delivery"] as? String))
        })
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
        msgs.append(Msg(.you, r.question))
        saveTranscript()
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
            keepDone(doneSince + ["Denied: " + m.approvals.map(\.what).joined(separator: ", ")])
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
        let chatQs = questions.filter { !$0.ping }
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
        recorder?.stop()  // the WAV is whole before transcribe reads it
        recorder = nil
        recording = nil
        levels = levels.map { _ in 0 }
        transcribing = true
        transcribe(voiceFile, engine: engine) { [weak self] text, err in DispatchQueue.main.async {
            guard let self else { return }
            self.transcribing = false
            if let text, !text.isEmpty {
                self.input += (self.input.isEmpty ? "" : " ") + text
                if let err { self.msgs.append(Msg(.note, "Voice: \(err); kept what it heard.")) }
            } else { self.msgs.append(Msg(.note, "Voice: \(err ?? "heard nothing").")) }
        }}
    }

    func doneNaming() {
        name = name.trimmingCharacters(in: .whitespaces)
        if name.isEmpty { name = "Greenlight" }
        editingName = false
    }

    func submit() {
        let t = input.trimmingCharacters(in: .whitespacesAndNewlines), fs = files
        guard !t.isEmpty || !fs.isEmpty else { return }  // files alone are a message
        if reading > 0 { return fileSays("Still reading your files: send in a moment.") }
        newerMessage()  // a newer message, even one dwim answers itself or sends a moment later
        if !t.isEmpty && input.first?.isWhitespace != true { sent = [Sent(t: t, at: Date())] + sent.filter { $0.t != t }.prefix(499) }  // ignorespace
        input = ""; files = []; fileNote = ""; refused = []  // the composer showed them
        if vim { vimKeys.mode = vimStart }
        let q = t.isEmpty ? nil : openChatQuestion  // typing answers this chat's open question
        if q == nil && fs.isEmpty && attached.allSatisfy(\.sent) && dwimCandidate(t) {  // a board command: done now, or Chief's if dwim.py won't
            return dwim(t, source: "chat") { [weak self] note in self?.send(note + t, shown: t) }
        }
        if let q, fs.isEmpty { answer(q, t) } else { if let q { answer(q, t, send: false); settleAnswer(q.id) }; send(t, files: fs) }  // with files: no answerBack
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
    func next() {
        guard run == nil else { return }
        var blockedHosts = Set<String>()
        guard let i = queue.firstIndex(where: { q in
            let h = hostNorm(q.on ?? chatHost)
            if clearingCount(on: h) > 0 || blockedHosts.contains(h) { return false }
            if q.waits && reading > 0 { blockedHosts.insert(h); return false }
            return true
        }) else { return carryOn() }  // nothing to send: one held back by the turn that just ended
        let q = queue.remove(at: i)
        let fs = q.waits ? files : q.files, no = q.waits ? refused : q.refused
        if q.waits { files = []; refused = [] }
        let told = no.isEmpty ? "" : "(Greenlight, not said by the user: files they tried to attach weren't: \(no.joined(separator: " ")) Tell them briefly.)\n"
        send(told + q.note + q.text, shown: q.display, files: fs, spoken: q.spoken, on: q.on, call: q.call, answering: q.answering)  // send() adds voiceNote
    }

    /// on: the host whose Chief takes this turn (an inbox ping's, which may not be the one the chat is switched to); nil: chatHost.
    func send(_ text: String, shown: String? = nil, files fs: [ChatFile] = [], spoken: Bool = false, on target: String? = nil, call: String? = nil,
              answering: Answering? = nil) {
        active()
        retractChatBanners()
        newerMessage()  // a newer message: the user moved on, or told Chief themselves
        let h = target ?? chatHost
        if run != nil || clearingCount(on: h) > 0 { queue.append(Queued(text: text, shown: shown, files: fs, spoken: spoken, on: target, call: call, answering: answering)); return }  // after Clear's `new`: it deletes attachments
        expireApprovals(as: "expired_replaced", save: false, only: { sameHost($0.host ?? chatHost, h) })
        let you = [shown ?? text, fs.map { "📎 \($0.name)" }.joined(separator: "  ")].filter { !$0.isEmpty }.joined(separator: "\n")
        msgs.append(Msg(.you, you))
        if !sameHost(h, chatHost) {  // the asking host's Chief gets the bare reply decisions.heard matches: not this chat's hexes, focus, --done or --only
            msgs.append(Msg(.note, "Answered on \(hostDisplayName(h)), where the question was asked."))
            let r = Run(shown ?? text, on: h); r.spoken = spoken; r.handOff = call; r.meterStale = true; r.answering = answering
            return start(r, chatSend(on: h, scoped: false), tellDone: false, stdin: text)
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
        if fs.isEmpty { let r = Run(shown ?? text, on: h); r.spoken = spoken; r.handOff = call; r.answering = answering; return start(r, chatSend(on: h), stdin: payload) }  // spoken: began() draws its instant card
        // chat.py send --attach: the message and the files as one JSON object (attach.py)
        let body = (try? JSONSerialization.data(withJSONObject: ["text": payload, "files": fs.map(\.json)])).map { String(decoding: $0, as: UTF8.self) } ?? ""
        let r = Run(you, on: h); r.files = fs; r.text = shown ?? text; r.spoken = spoken; r.handOff = call
        start(r, chatSend(on: h) + " --attach", stdin: body)
    }

    // The idle check-in: at the Mac but nothing done in Greenlight (chat, a card's button, typing in a Basement terminal) for
    // checkInMins, greenlight asks the chat what to work on next, once per quiet stretch.
    // ponytail: work outside Greenlight (an editor, a browser) doesn't count; count pushes from the scan if it nags then
    @Published var checkInMins = ud.object(forKey: "checkInMins") as? Int ?? 30 { didSet { ud.set(checkInMins, forKey: "checkInMins") } }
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
    @Published var watch = ud.object(forKey: "watch") as? Bool ?? true { didSet { ud.set(watch, forKey: "watch") } }
    var focus = "", focusSent = ""  // the window you were last in, described for Chief (noteFocus)
    // The projects this Chief's window shows (its own pick; the main one's: the floor that's up) as JSON, while it's up: Chief's BOARD
    // and the watch have only these. nil: every project (none picked, or no window up: you're in the menubar alone). App.pickScope.
    var scope: () -> String? = { nil }
    var chatSend: String { chatSend(on: chatHost) }
    func chatSend(on h: String, scoped: Bool = true) -> String {
        let only = (scoped ? scope() : nil).map { " --only \(shellQuote($0))" } ?? ""
        let fbs = fallbackCLIArgs(activeChatFallbacks, explicit: modelFallbacks != nil)
        let peers = isLocalHost(h) && !isLocalHost(host) ? "GREENLIGHT_PEERS=\(shellQuote(host)) " : ""  // Chief on the Mac sees the server's workspaces (peers.py, #292)
        return "\(peers)\(chief(on: h)) send --model \(shellQuote(model)) --effort \(shellQuote(effort))\(fbs) --name \(shellQuote(name))" + only + (verbose ? " --verbose" : "")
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

    @Published private var clearingByHost = [String: Int]()  // per-host `chat.py new`s in flight: an offline old host never blocks the new one
    var clearing: Int { clearingCount(on: chatHost) }
    func clearingCount(on targetHost: String) -> Int { clearingByHost[hostNorm(targetHost)] ?? 0 }
    private(set) var chatEpoch = 0  // bumped on clear/switchProject so late DWIM replies don't land in the new chat

    private func resetLocalState(keepQueue: Bool, clearAttached: Bool, note: String) {
        chatEpoch += 1
        pointed = nil
        canvas.reset()  // a new conversation starts without the last one's canvas, its cards included (#208)
        cancelPlans()
        for work in launchWorks.values { work.cancel() }
        launchWorks.removeAll()
        for t in toasts where t.pending { toastListeners.removeValue(forKey: t.id) }
        toasts.removeAll { $0.pending }
        abandonPendingAnswers(reason: "chat cleared before sending", includeQueue: !keepQueue)
        if let r = run { r.files = []; keepDone(r.told + doneSince); r.told = []; stop(); run = nil }  // discard late events from the cleared conversation; the new one hears its buttons
        ud.removeObject(forKey: pendingKey); ud.removeObject(forKey: lostKey)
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
        savedScroll = nil; scrollSaveWork?.cancel(); scrollSaveWork = nil; ud.removeObject(forKey: scrollKey)
        focusSent = ""  // the new conversation hasn't heard where you are
        picks += 1; light([], false)  // nor lit anything
        if voice.on { voice.wait("Listening", note); if !keepQueue { voice.dropPending() }; voice.turnsGone() }
        questions.removeAll { !$0.ping && $0.answer == nil }  // their conversation is gone
        heldBanners.removeAll { $0.freeform }  // its turns' held banners too: a reply would reach the new conversation
        let chats = Set(questions.filter { !$0.ping }.map(\.id))  // an answer to its question still queued: a failure leaves it closed, unheld
        answersSending = Dictionary(uniqueKeysWithValues: answersSending.map { id, a in
            (id, chats.contains(id) ? (nil, a.closed ?? "(cleared)", a.at) : a)
        })
        context = 0; window = 0  // the next harness reports its own window
    }

    private func sendNew(on targetHost: String) {
        let key = hostNorm(targetHost)
        clearingByHost[key, default: 0] += 1
        ssh("\(chief(on: targetHost)) new", on: targetHost, onExit: { [weak self] _ in
            guard let self else { return }
            let left = max(0, (self.clearingByHost[key] ?? 1) - 1)
            self.clearingByHost[key] = left == 0 ? nil : left
            guard left == 0 else { return }
            self.next()
        })
    }

    func clear(keepQueue: Bool = false) {
        resetLocalState(keepQueue: keepQueue, clearAttached: false, note: "Context cleared. New conversation.")
        sendNew(on: chatHost)
    }

    /// Startup host sync: updates which host Chief uses for the restored project without wiping its saved transcript.
    func syncChatHost(_ targetHost: String) {
        chatHost = targetHost
        syncConnected()
    }

    /// Switching project in the project selector clears the chat context and starts a fresh chat on that project's host.
    func switchProject(to targetHost: String, label projectLabel: String) {
        let oldHost = run?.runHost ?? chatHost
        resetLocalState(keepQueue: false, clearAttached: true, note: switchProjectNote(project: projectLabel, host: targetHost))
        chatHost = targetHost
        syncConnected()
        sendNew(on: oldHost)
        if !sameHost(targetHost, oldHost) { sendNew(on: targetHost) }
    }

    func stop() {
        cancelPlans()
        guard let r = run, !r.stopping else { return }
        r.stopping = true
        r.status = "Stopping"; r.thinking = false
        ssh("\(chief(on: r.runHost)) stop", on: r.runHost)
    }

    /// tellDone: a chat turn (all but Compact) takes the buttons pressed since the last one (acted) as chat.py's --done, kept
    /// out of the message so its reply header and the check-in/watch marker still lead it (decisions.heard, turn_kind).
    private func start(_ r: Run, _ remote: String, tellDone: Bool = true, stdin: String) {
        run = r
        var remote = remote
        if tellDone && !doneSince.isEmpty {
            r.told = doneSince; doneSince = []
            remote += " --done " + shellQuote(r.told.joined(separator: "\n"))
        }
        r.model = model
        tps = 0; outTok = 0
        log(.chief, name, .status, r.watch ? "watch: \(r.question)" : r.checkIn ? "check-in: \(r.question)" : "asked: \(r.question)")
        if !r.watch && !r.checkIn { voice.began(r) }
        proc = ssh(remote, on: r.runHost, stdin: stdin, mux: false, onLine: { [weak self] l in self?.event(l, r) }, onExit: { [weak self] code in
            guard let self, self.run === r, !r.gotDone else { return }
            self.lost(r, code)
        })
    }

    /// The turn saved when the app last quit mid-reply: followed from its first event, so its steps and reply come back.
    func resumeTurn() {
        guard run == nil, let key = [pendingKey, lostKey].first(where: { ud.dictionary(forKey: $0) != nil }),
              let p = ud.dictionary(forKey: key) else { return }
        ud.removeObject(forKey: key)
        guard let id = p["id"] as? String, id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { return }  // not one chat.py made
        let r = Run(p["question"] as? String ?? "The reply in progress", on: p["host"] as? String ?? chatHost)  // where it runs, even if the project moved since
        if !sameHost(r.runHost, chatHost) { r.meterStale = true }
        r.watch = p["watch"] as? Bool ?? false; r.checkIn = p["checkIn"] as? Bool ?? false
        r.turnId = id; r.model = model; r.resumed = true
        savePending(r, id)  // until its reply, as for any turn
        run = r
        log(.chief, name, .status, "picking up the reply that was running when Greenlight quit")
        followTurn(r, id)
    }

    /// `chat.py follow`: the turn's events from its first. The ones this Run already applied are skipped (the log only grows,
    /// and `send` streamed the same lines), so a refollow neither logs nor speaks anything twice.
    private func followTurn(_ r: Run, _ id: String) {
        r.seen = 0
        proc = ssh("\(chief(on: r.runHost)) follow \(shellQuote(id))", on: r.runHost, mux: false, onLine: { [weak self] l in
            guard Core.turnLine(l) != nil else { return }  // counted as event() counts them
            r.seen += 1
            guard r.seen > r.applied else { return }
            r.refollows = 0  // something new: the connection works again
            self?.event(l, r)
        }, onExit: { [weak self] code in
            guard let self, self.run === r, !r.gotDone else { return }
            if code == 3 {  // pruned, or cleared from another window: nothing to wait for
                self.finish(r, ok: false, text: r.resumed ? "The reply that was running when Greenlight quit is gone." : "This reply is no longer on \(hostDisplayName(r.runHost)).")
                return
            }
            self.lost(r, code)
        })
    }

    /// A whole JSON object, as `follow` writes every line: a piece cut off by a drop (ssh hands over its last bytes at exit) or
    /// a stray line isn't one, so it isn't counted, and a refollow sends the line whole.
    private static func turnLine(_ l: String) -> [String: Any]? {
        l.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
    }

    /// The connection ended before the reply. Quitting: the turn goes on, and the next launch follows it. A dropped connection:
    /// the turn still runs on the host, so follow it again (five tries, backing off from refollowDelay: about a minute) before
    /// calling it lost; even then its id stays, so the next launch picks the reply up.
    private func lost(_ r: Run, _ code: Int32) {
        if Core.quitting { return }
        if let id = r.turnId, !r.stopping, r.refollows < 5 {
            let wait = Core.refollowDelay * Double(1 << r.refollows)
            r.refollows += 1
            r.status = "Reconnecting to \(hostDisplayName(r.runHost))"
            DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in
                guard let self, self.run === r, !r.gotDone else { return }
                self.followTurn(r, id)
            }
            return
        }
        if !r.stopping, let id = r.turnId { savePending(r, id, as: lostKey) }  // still running there: the next launch follows it
        finish(r, ok: false, text: r.stopping ? "Stopped." : Core.lostText(r.runHost, code))
    }

    /// Why a turn ended without its reply: a Mac with no greenlight to run gets the fix, not a dropped-connection notice.
    static func lostText(_ h: String, _ code: Int32, server: String = host) -> String {
        if isLocalHost(h) && !isLocalHost(server) && (code == localBackendMissing || (code == 2 && !FileManager.default.fileExists(
            atPath: (hostPaths(for: h, defaultHost: server).code as NSString).expandingTildeInPath + "/scripts/chat.py"))) {
            return "Greenlight's scripts aren't on this Mac, and copying them from \(server) failed (exit \(code)). "
                + "Check that this Mac can ssh to \(server), or set localGreenlightCode to a greenlight checkout here."
        }
        return "Lost the connection to \(hostDisplayName(h)) (exit \(code))."
    }

    private func event(_ l: String, _ r: Run) {
        guard run === r, let j = Core.turnLine(l) else { return }
        if j["e"] as? String != "turn" { r.applied += 1 }  // the turn's own lines, as `follow` sends them again (seen)
        guard let e = j["e"] as? String else { return }
        if !isLocalHost(r.runHost) { serverConnected = true }
        syncConnected()
        switch e {
        case "turn":
            guard let id = j["id"] as? String else { break }
            r.turnId = id
            savePending(r, id)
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
            if !r.stopping { r.status = j["text"] as? String ?? r.status; r.thinking = j["thinking"] as? Bool ?? false; voice.status(byline(r, now: Date(), lead: true)) }
            if let t = j["text"] as? String, t != r.steps.last?.title { log(.chief, name, .status, t) }  // a step's own title is its call line
        case "step":
            let s = Step(id: j["id"] as? String ?? UUID().uuidString, title: j["title"] as? String ?? "", detail: j["detail"] as? String ?? "")
            r.steps.append(s); r.call = j["call"] as? String ?? ""
            if !r.stopping { r.status = s.title; r.thinking = false; voice.status(byline(r, now: Date(), lead: true)) }
            log(.chief, name, .call, r.call.isEmpty ? [s.title, s.detail].filter { !$0.isEmpty }.joined(separator: ": ") : r.call)
            if let input = j["input"] as? String, !r.call.contains(input) { log(.chief, name, .input, input) }  // the whole call, when the line cut it short
        case "step_done":
            if let i = r.steps.lastIndex(where: { $0.id == j["id"] as? String }) {  // the newest: a rerun's codex reuses item ids
                r.steps[i].ok = j["ok"] as? Bool ?? true
                r.steps[i].out = j["out"] as? String ?? ""
                r.steps[i].end = Date()
                let out = j["full"] as? String ?? r.steps[i].out, ok = r.steps[i].ok == true
                log(.chief, name, ok ? .output : .failed, "\(ok ? "" : "failed · ")\(fmt(Date().timeIntervalSince(r.steps[i].start)))" + (out.isEmpty ? " · no output" : "\n" + out))
            }
        case "plan":
            let n = j["total"] as? Int ?? 0, k = j["done"] as? Int ?? 0, t = j["title"] as? String ?? ""
            r.plan = n > 0 ? Plan(done: k, total: n, title: t, eta: j["eta"] as? Double, at: Date()) : nil
            if !r.stopping { voice.status(byline(r, now: Date(), lead: true)) }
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
        case "text_reset": r.open = r.open ?? staged(r.live).open; r.live = ""; voice.said = 0; voice.textReset()  // an [open: …] in a block the next one replaces still counts
        case "text":  // a whole message (codex, opencode) shows but isn't spoken yet: it may be a progress note the reply restates;
            r.live += j["delta"] as? String ?? ""; r.textAt = Date()  // finished() speaks the reply (from said = 0) at done
            if !r.watch && !r.checkIn && j["whole"] as? Bool != true { voice.live(r) }
        case "usage":
            if let c = j["context"] as? Int, c > 0, !r.meterStale { context = c }
            if let t = j["tps"] as? Double { tps = t; if t > 0 { lastTps = t } }
            if let o = j["out"] as? Int { outTok = o }
        case "done":
            r.gotDone = true
            if let c = j["context"] as? Int, c > 0, !r.meterStale { context = c }
            let ok = j["ok"] as? Bool ?? false, w = j["window"] as? Int ?? 0
            if w > 0 || ok, !r.meterStale { window = w }  // a good turn without a window (codex unread, opencode, pi): unknown, not the last harness's
            var text = j["text"] as? String ?? ""
            if !ok, let note = staleBackendNote(model: r.model, error: text, host: r.runHost, code: hostPaths(for: r.runHost).code) { text = note }
            if r.question == "Compact context" {
                if ok, !r.meterStale, j["context"] as? Int == 0 { context = 0 }
                if text.isEmpty { text = "Compacted. Context is now \(kfmt(context))." }
            }
            finish(r, ok: ok, text: r.stopping ? "Stopped." : text, questionStatus: j["question_status"] as? String,
                   questionID: j["question_id"] as? String)
        default: break
        }
    }

    func finish(_ r: Run, ok: Bool, text: String, questionStatus: String? = nil, questionID: String? = nil) {
        ud.removeObject(forKey: pendingKey)
        if let a = r.answering {  // a failed turn sends the question back, unless its host already recorded the answer (it stands there)
            let owner = a.owner ?? self
            if ok && !r.stopping { owner.answerLanded(a.q, a.text, "done") } else if a.recorded { owner.settleAnswer(a.q.id) } else { owner.answerBack(a.q, a.text, "failed", String(text.prefix(200))) }
        }
        if !ok { keepDone(r.told + doneSince); r.told = [] }  // Chief may not have heard them: the next turn says them again
        log(.chief, name, ok ? .status : .failed, (ok ? "replied in \(fmt(Date().timeIntervalSince(r.start)))" : "ended: \(text)")
            + (outTok > 0 ? " · ↓ \(kfmt(outTok)) tokens" : "") + (ok && r.watch && text.lowercased().hasPrefix("(nothing)") ? " · nothing to ask" : ""))
        if r.watch && (text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().hasPrefix("(nothing)") || !ok) {  // nothing to ask: no trace
            run = nil; tps = 0
            if !hasPendingApproval { next() }  // after Clear: its own exit sends them; keep queued turns behind open approvals
            return
        }
        if !ok && r.spoken && !r.files.isEmpty {  // hands-free, the next thing said would send them again (and fail again, if refused): say so, don't resend
            fileSays("Not sent: \(r.files.map(\.name).joined(separator: ", ")). Drop them again to send them with what you say next.")
        } else if !ok && !r.files.isEmpty {  // not sent, or sent and failed: the files come back to try again, ahead of any added since, as many as fit
            var back = files  // files added since stay; the failed send's join them as far as they fit
            for f in r.files where back.count < ChatFile.maxFiles && back.reduce(f.data.count, { $0 + $1.data.count }) <= ChatFile.maxTotal && !back.contains(where: { $0.id == f.id }) { back.append(f) }
            files = back
            if input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { input = r.text }  // and what was said about them
            let out = r.files.filter { f in !back.contains { $0.id == f.id } }.map(\.name)
            fileSays(out.isEmpty ? "Your files are back above the field, to send again."
                     : "Not sent and no room beside the files you added: \(out.joined(separator: ", ")). Attach them again to send them.")
        }
        var st = staged(text)
        if ok && !r.stopping { st.applyQuestionStatus(questionStatus) }
        let parts = st.parts, body = st.shown.isEmpty ? "(no reply)" : parts.shown, options = parts.options  // the transcript: the gist, then any [screen] detail
        let gist = parts.detail == nil ? body : parts.gist
        let spoken = st.questionExpired ? [gist, Staged.expiredQuestionNotice].filter { !$0.isEmpty }.joined(separator: "\n\n") : gist
        if !r.stopping && ok { voice.finished(st, spoken, detail: parts.detail) }
        else if !r.watch && !r.checkIn {  // a failure says the gist, never the detail
            voice.failed(parts.detail == nil ? body : parts.gist.isEmpty ? "It stopped. What it wrote is in the transcript." : parts.gist)
        }
        let onChat = sameHost(r.runHost, chatHost)
        let m = Msg(.greenlight, body)
        m.steps = r.steps.map { var s = $0; if s.end == nil { s.end = Date() }; return s }
        m.duration = Date().timeIntervalSince(r.start)
        m.options = options
        m.questionExpired = st.questionExpired
        if !onChat { m.host = r.runHost }
        m.approvals = r.stopping ? [] : r.approvals
        if !m.approvals.isEmpty {
            if !m.approvals.contains(where: \.runnable) { m.decided = "blocked" }  // nothing to approve: it doesn't hold the queue
            else { m.approvalsAt = Date(); approvalsRev &+= 1 }
        }
        if ok { acceptApproval(r) }  // older backends only signal acceptance through a successful turn
        if r.pendingApproval == nil {
            expireApprovals(as: "expired_replaced", save: false, only: { sameHost($0.host ?? chatHost, r.runHost) })
        }
        m.failed = !ok
        if drawsCanvas(r, ok: ok, voiceOn: voice.on), let call = canvasCall(st) { canvas.draw(call.f, call.arg); m.canvas = true }  // a typed reply's canvas (#208); voice mode has its stage
        msgs.append(m)
        var chatQ: Question?
        let chatVisible = popoverShown()
        let turnKind = r.checkIn ? "check-in" : r.watch ? "watch" : "chat"
        if ok && !options.isEmpty {
            var q = Question(text: body, options: options, ping: false)
            q.host = r.runHost  // retain the asking host when this window later switches projects
            q.rows = st.hexes.map { resolveHexes($0, pucks, scope: onChat ? scope() : nil) }
            q.decisionID = questionID
            if r.checkIn || r.watch { q.delivery = r.delivery }
            q.kind = turnKind
            if chatVisible || r.stopping { q.deferredToRound = true }  // Chat is already open (no banner posted): never light menu bar needs-you (#650)
            questions.append(q); chatQ = q
        }
        if ok && !r.stopping && !parts.shown.isEmpty {  // light up the hexes it's about, until the next reply (cleared now, so a failed call can't leave old ones lit)
            picks += 1
            let n = picks
            light([], false)
            let window = onChat ? scope() : nil  // the scope this turn's Chief had: its window's workspaces first
            if let h = st.hexes { light(resolveHexes(h, pucks, scope: window), true) }  // Chief said which: no guessing
            else { pickHexes(body, dwimScopedPucks(pucks, window), asked: asksToShow(r.question)) { [weak self] names, open in if n == self?.picks { self?.light(names, open) } } }
        }
        run = nil
        tps = 0
        if ok && !r.stopping && !r.watch && !r.checkIn {
            if let w = st.console {
                if let c = r.carry, keyAt > c.typed ?? .distantPast || c.moved == "done" {
                    msgs.append(Msg(.note, "Next: \(w), not opened: you may still be typing in \(c.name)'s terminal."))
                } else { openConsole(w) }
                if !r.superseded { point(w, on: r.runHost) }
            }
            if let u = st.open ?? r.open { browse(u) }  // the reply's own [open: URL], else one from a block before it
        }
        let doReset = ok && st.reset && onChat
        if doReset {  // [chat: reset]: after this reply, which says so; what's queued goes to the new conversation, once it's clear
            let key = hostNorm(chatHost), epoch = chatEpoch
            clearingByHost[key, default: 0] += 1  // now, so nothing sent before the clear goes to the old conversation
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                let left = max(0, (self.clearingByHost[key] ?? 1) - 1)
                self.clearingByHost[key] = left == 0 ? nil : left
                if self.chatEpoch == epoch { self.clear(keepQueue: true) }
                else if left == 0 { self.next() }
            }
        }
        if !chatVisible && !r.stopping {
            let said = st.questionExpired ? Staged.expiredQuestionNotice :
                [spoken, parts.detail ?? ""].filter { !$0.isEmpty }.joined(separator: "\n\n")
            let notifyWs = chatQ?.targetWorkspaces ?? st.hexes.map { resolveHexes($0, pucks, scope: onChat ? scope() : nil) }
            if r.delivery != "board" && inOwnScope(workspaces: notifyWs, pingHost: r.runHost) { missed += 1 }
            let title = r.checkIn ? "\(name): what to work on next" : r.watch ? "\(name) asks" : "Done: \(r.question.prefix(60))"
            notify(title: title, body: String(said.prefix(240)), subtitle: r.checkIn || r.watch ? nil : fmt(m.duration),
                   reply: !st.questionExpired, questionID: chatQ?.id, freeform: !st.questionExpired, delivery: r.delivery,
                   pingKind: turnKind, ts: chatQ?.ts ?? Date(), budget: (r.checkIn || r.watch) && chatQ?.inQueue == true,
                   workspaces: notifyWs, pingHost: r.runHost)  // Chief's own question waits for a round; a reply you're waiting on doesn't
        }
        if !doReset && !hasPendingApproval { next() }  // a reset sends it once clear; pending approvals wait for a decision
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
    /// Tails `h`'s outbox.jsonl: the configured host's, and (macSide) this Mac's too, whose scan asks about its own workspaces.
    func tailOutbox(on h: String = host) {
        let n = seen(h), from = n < 0 ? "$(wc -l < \"$f\" | tr -d ' ')" : "\(n)", main = sameHost(h, host)
        let p = ssh("f=\(shellPath(hostPaths(for: h).home))/outbox.jsonl; touch \"$f\"; n=\(from); echo \"#start $n $(wc -l < \"$f\" | tr -d ' ')\"; tail -n +$((n+1)) -F \"$f\" 2>/dev/null",
            on: h, mux: false,
            onLine: { [weak self] l in self?.ping(l, from: h) },
            onExit: { [weak self] _ in  // network drop, sleep, host reboot: reconnect
                self?.outboxExited(h)
                if main { self?.serverConnected = false; self?.syncConnected() }
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { self?.tailOutbox(on: h) }
            })
        if main { outboxProc = p } else { localOutboxProc = p }
    }

    func ping(_ l: String, from h: String = host) {
        if l.hasPrefix("#start ") {
            let nums = l.dropFirst(7).split(separator: " ").compactMap { Int($0) }  // "#start <from> <lines then>"
            setSeen(nums.first ?? 0, h)
            outboxEnd[hostNorm(h)] = nums.count > 1 ? nums[1] : nums.first ?? 0  // the backlog it replays ends there
            outboxStarted[hostNorm(h)] = Self.outboxNow()
            if sameHost(h, host) { serverConnected = true; syncConnected() }
            reconcileSending(on: h)  // an answer the last run quit while sending
            return
        }
        setSeen(seen(h) + 1, h)
        guard let d = l.data(using: .utf8), let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return }
        let mine = { (q: Question) in q.ping && sameHost(self.askedOn(q), h) }  // a line only touches the pings its own host sent
        if let k = j["resolve"] as? String {  // greenlight noticed the question no longer applies: close it quietly
            let why = j["why"] as? String ?? "no longer needed"
            let resolvedBid = (sameHost(h, host) ? "" : hostNorm(h) + ":") + k
            var toRetract = [resolvedBid]
            closeSending(where: { $0.key == k && mine($0) }, as: "(resolved: \(why))")
            unmarkEarlierSends { $0.key == k && mine($0) }
            for i in questions.indices where questions[i].answer == nil && questions[i].key == k && mine(questions[i]) {
                questions[i].answer = "(resolved: \(why))"
                questions[i].awayHeldAt = nil
                toRetract.append(bannerKey(for: questions[i]))
                if replyingTo == questions[i].id { replyingTo = nil }
                if questions[i].inQueue { noteDeskSettled(at: (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()) }
            }
            retractBanners(toRetract)
            return
        }
        if let rid = j["resolve_record"] as? String {  // keyless deadline closed as stale on the host
            let why = (j["reason"] as? String) ?? "stale"
            var toRetract = [String]()
            closeSending(where: { $0.record == rid && mine($0) }, as: "(resolved: \(why))")
            unmarkEarlierSends { $0.record == rid && mine($0) }
            for i in questions.indices where questions[i].answer == nil && questions[i].record == rid && mine(questions[i]) {
                questions[i].answer = "(resolved: \(why))"
                questions[i].awayHeldAt = nil
                heldBanners.removeAll { $0.questionID == questions[i].id }
                toRetract.append(bannerKey(for: questions[i]))
                if replyingTo == questions[i].id { replyingTo = nil }
                if questions[i].inQueue { noteDeskSettled(at: (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()) }
            }
            retractBanners(toRetract)
            return
        }
        if let oldKey = j["reopen"] as? String {  // situation dedupe reopened an auto-resolved ping quietly (no new banner)
            let newKey = (j["key"] as? String) ?? (oldKey.isEmpty ? nil : oldKey)
            let recId = j["record"] as? String
            let ts = (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date()
            let matchesKeyOrRec: (Question) -> Bool = { q in
                (recId != nil && q.record == recId) || (!oldKey.isEmpty && q.key == oldKey) || (newKey != nil && q.key == newKey)
            }
            if let i = questions.lastIndex(where: { mine($0) && ($0.answer?.hasPrefix("(resolved:") == true) && matchesKeyOrRec($0) }) {
                var q = questions[i]
                q.answer = nil
                q.key = newKey
                q.ts = ts
                if let r = recId { q.record = r }
                if let d = j["delivery"] as? String { q.delivery = normalizeDelivery(d) }  // today's policy for its kind (#636)
                if let pk = j["ping_kind"] as? String { q.kind = Self.normalizePingKind(pk, key: newKey) }
                q.deadline = Self.parseDeadline(j["deadline"])
                q.deferredToRound = true  // quiet reopen posts no banner: waits in Decision Queue / next round (#650)
                q.bannerReason = nil
                q.bannerShortReason = nil
                if q.ws?.isEmpty ?? true, let w = (j["ws"] as? [String])?.filter({ !$0.isEmpty }), !w.isEmpty {
                    q.ws = w  // a board ping lives on its cards; never move one that already names its own
                }
                questions[i] = q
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
        if aid == nil, let i = questions.firstIndex(where: { mine($0) && $0.answer == nil && $0.text == text && $0.options == options && $0.key == key && $0.deliveryPolicy == delivery }) {
            if let r = recId, questions[i].record != r { questions[i].record = r }  // asked again under a new record (its head moved): answer that one
            if questions[i].deadline != deadline { questions[i].deadline = deadline }
            if questions[i].kind != pk || (questions[i].budgetExempt == true) != exempt {  // re-classified: a held one is released by its new kind, its banner rebuilt with it (flushAwayHeld)
                questions[i].kind = pk; questions[i].budgetExempt = exempt ? true : nil
                heldBanners.removeAll { $0.questionID == questions[i].id }
            }
            logNotify(pingKind: pk, shown: false, why: bannerSuppression(pk, delivery: delivery, workspaces: questions[i].targetWorkspaces, pingHost: askedOn(questions[i])) ?? "replaced", reply: session == 0)  // a desk/board/quiet/project/away repeat never had a banner to replace
            return
        }
        let sameOpen: (Question) -> Bool = { q in
            mine(q) && ((recId != nil && q.record == recId) || (key != nil && q.key == key) || (key == nil && q.key == nil && q.text == text))
        }
        var fresh = true  // a newer ping about the same workspace replaces the open one
        var supersededBanners = [String]()
        closeSending(where: sameOpen, as: "(superseded)")
        unmarkEarlierSends(where: sameOpen)
        for i in questions.indices where questions[i].answer == nil && sameOpen(questions[i]) {
            questions[i].answer = "(superseded)"
            questions[i].awayHeldAt = nil
            supersededBanners.append(bannerKey(for: questions[i]))
            if replyingTo == questions[i].id { replyingTo = nil }
            fresh = false
        }
        let nid = (sameHost(h, host) ? "" : hostNorm(h) + ":") + (key ?? "question:\(text)")  // one banner per host's key
        let staleSuperseded = supersededBanners.filter { $0 != nid }
        if !staleSuperseded.isEmpty { retractBanners(staleSuperseded) }
        var q = Question(text: text, options: options, ping: true, ts: (j["ts"] as? Double).map { Date(timeIntervalSince1970: $0) } ?? Date(), key: key,
                         ws: ws?.isEmpty == false ? ws : nil, delivery: delivery, kind: pk)
        q.record = recId
        q.deadline = deadline
        q.host = h  // the reply goes to the host that asked; a ping saved before this field answers on `host` (answer())
        let qWs = q.targetWorkspaces, qHost = askedOn(q)
        if let aid, let chose {  // answered for you (auto tier 1, or a deadline default at the round): in Answered
            let isDeadline = (auto?["via"] as? String) == "deadline"
            q.answer = isDeadline ? "Deadline: \(chose)" : "Auto: \(chose)"; q.auto = aid
            questions.append(q)
            let body = isDeadline ? "Deadline default carried out: \(chose). Undo within 24 h under Answered.\n\(text)"
                : "Answered for you: \(chose). Ask again under Answered in the bell.\n\(text)"
            return notify(title: name, body: body, subtitle: isDeadline ? "Deadline default" : "Answered for you", reply: false, id: nid,
                          delivery: q.deliveryPolicy, pingKind: pk, ts: q.ts, workspaces: qWs, pingHost: qHost)
        }
        if let s = j["suggest"] as? [String: Any], let ch = s["choice"] as? String, options.contains(ch) {
            q.suggest = Suggest(choice: ch, prob: (s["prob"] as? NSNumber)?.doubleValue ?? 0, count: (s["count"] as? NSNumber)?.intValue ?? 0,
                                agree: (s["agree"] as? NSNumber)?.intValue ?? 0)
        }
        if exempt { q.budgetExempt = true }  // kept for a banner rebuilt after a restart (flushAwayHeld), which only has `kind` (pk)
        questions.append(q)
        if !popoverShown() && fresh && q.inQueue {
            if allowsBanner(workspaces: qWs, pingHost: qHost) { unread += 1 }
            if inOwnScope(workspaces: qWs, pingHost: qHost) { missed += 1 }
        }
        notify(title: name, body: text, subtitle: nil, reply: true, id: nid, questionID: q.id, delivery: q.deliveryPolicy, pingKind: pk, ts: q.ts, budget: !exempt,
               workspaces: qWs, pingHost: qHost)
    }

    static func parseDeadline(_ raw: Any?) -> Deadline? {
        guard let d = raw as? [String: Any],
              let rawAt = d["at"], !(rawAt is Bool),
              let at = (rawAt as? NSNumber)?.doubleValue, at.isFinite, at > 0,
              let label = d["label"] as? String, !label.isEmpty,
              let choice = d["choice"] as? String, !choice.isEmpty else { return nil }
        return Deadline(at: at, label: label, choice: choice)
    }

    static let notifyWhyTokens: Set<String> = ["shown", "quiet", "policy_desk", "policy_board", "replaced", "away", "budget", "project"]
    static let pingOpenViaTokens: Set<String> = ["banner", "glance", "queue", "inbox", "board"]
    static var suppressNotifyDiag: Bool { (devDir != nil || (selftest && !unittest)) && !uitest }

    /// A ping kind token safe for Diag (lowercase enum-like token, never free text, long IDs or workspace names).
    static func normalizePingKind(_ raw: String?, key: String? = nil) -> String {
        let isLong: (String) -> Bool = { $0.range(of: #"[a-z0-9]{25,}"#, options: .regularExpression) != nil }
        if let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           s.range(of: #"^[a-z0-9][a-z0-9_.:+-]{0,47}$"#, options: .regularExpression) != nil,
           !isLong(s) {
            return s
        }
        if let k = key, k.hasPrefix("@") {
            let head = String(k.dropFirst()).split(maxSplits: 1, whereSeparator: { $0 == ":" || $0 == "!" }).first.map(String.init) ?? ""
            let slug = head.lowercased()
                .replacingOccurrences(of: #"[^a-z0-9]+"#, with: "-", options: .regularExpression)
                .trimmingCharacters(in: CharacterSet(charactersIn: "-"))
                .replacingOccurrences(of: #"(-[\d.]+[a-z]?)+$"#, with: "", options: .regularExpression)
            if !slug.isEmpty, slug.count <= 48, !isLong(slug) { return slug }
        }
        return "other"
    }

    private var activeBannerIDs = Set<String>()
    private var paneBannerIDs = [String: Set<String>]()
    private var chatBannerIDs = Set<String>()
    private var roundBannerIDs = Set<String>()
    var retractedBannerIDs = [String]()  // --uitest / --unittest inspection of retracted Notification Center banners

    /// Retracts delivered and pending macOS Notification Center banners and clears local tracking state.
    func retractBanners(_ ids: [String]) {
        let unique = Array(Set(ids.filter { !$0.isEmpty }))
        guard !unique.isEmpty else { return }
        let idSet = Set(unique)
        activeBannerIDs.subtract(idSet)
        chatBannerIDs.subtract(idSet)
        roundBannerIDs.subtract(idSet)
        heldBanners.removeAll { idSet.contains($0.id) }
        for k in Array(paneBannerIDs.keys) {
            paneBannerIDs[k]?.subtract(idSet)
            if paneBannerIDs[k]?.isEmpty == true { paneBannerIDs.removeValue(forKey: k) }
        }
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
        return (sameHost(h, host) ? "" : hostNorm(h) + ":") + (q.key ?? "question:\(q.text)")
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
        if let bid = info["bannerID"] as? String { activeBannerIDs.remove(bid) }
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

    static let defaultRoundTimes = ["08:30", "12:30", "16:30", "00:30"]
    static let defaultBannerBudget = 3
    static let defaultAlwaysInterrupt = ["ci-outage", "forge-outage", "automation-failed"]
    static let roundCatchUpSecs: TimeInterval = 30 * 60

    struct RoundState: Equatable {
        let slot: String
        let n: Int
        let settled: Int
    }

    // --uitest starts with no rounds and no budget unless a test sets them: the wall clock mustn't post a round banner, or a
    // fourth banner vanish, mid-suite (its tests read `lastBanner`).
    @Published var roundTimes: [String] = ud.stringArray(forKey: "roundTimes") ?? (uitest ? [] : Core.defaultRoundTimes) {
        didSet { ud.set(roundTimes, forKey: "roundTimes"); deskCaughtUp = true; briefCaughtUp = true }  // a schedule set now never reaches back to the launch
    }
    @Published var briefsEnabled: Bool = (ud.object(forKey: "briefsEnabled") as? Bool) ?? true {
        didSet { ud.set(briefsEnabled, forKey: "briefsEnabled") }
    }
    @Published var speakBriefs: Bool = ud.bool(forKey: "speakBriefs") {
        didSet { ud.set(speakBriefs, forKey: "speakBriefs") }
    }
    @Published var roundTimesDraft = ""  // the Settings field's text: syncDeskDrafts fills it when the pane appears
    @Published var bannerBudget: Int = (ud.object(forKey: "bannerBudget") as? Int) ?? (uitest ? -1 : Core.defaultBannerBudget) {
        didSet { ud.set(bannerBudget, forKey: "bannerBudget") }
    }
    @Published var alwaysInterrupt: [String] = ud.stringArray(forKey: "alwaysInterrupt") ?? Core.defaultAlwaysInterrupt {
        didSet { ud.set(alwaysInterrupt, forKey: "alwaysInterrupt") }
    }
    @Published var alwaysInterruptDraft = ""
    func syncDeskDrafts() {
        roundTimesDraft = roundTimes.joined(separator: ", "); roundTimesError = nil  // the saved times again: nothing invalid shows
        alwaysInterruptDraft = alwaysInterrupt.joined(separator: ", ")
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
    func commitAlwaysInterrupt() {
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

    static func parseAlwaysInterruptCSV(_ text: String) -> [String] {
        var seen = Set<String>()
        var out: [String] = []
        for raw in text.split(whereSeparator: { $0 == "," || $0 == "\n" }) {
            let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { continue }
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
            if agentState(p) == "waiting" { boardDecisions += 1 }
            if p["steward_drift"] != nil && !(p["steward_drift"] is NSNull) { boardDecisions += 1 }
            if p["state"] as? String == "raised" && !asked.contains(askedKey(p["name"] as? String ?? "", p["_runHost"] as? String)) { boardDecisions += 1 }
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

    /// Checks whether a scheduled round slot is due; fires at most once per slot with "Round: N decisions, M settled without you".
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
        pendingRound = state
        let body = "Round: \(n) \(n == 1 ? "decision" : "decisions"), \(settled) settled without you"
        notify(title: name, body: body, subtitle: nil, reply: false, id: "round:\(due.slotKey)",
               delivery: "banner", pingKind: "round", roundMeta: ["slot": due.slotKey, "settled": settled], now: now, calendar: calendar)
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
                self.deliverBrief(payload, slot: due.slotKey, now: doneAt, calendar: calendar)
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
        var cmd = "\(py)/brief.py \(kind) --json --record"
        if uitest { cmd += " --no-model" }
        if let u = awayUntil, !u.isEmpty { cmd += " --away-until \(shellQuote(u))" }
        var out = ""
        ssh(cmd, onLine: { out += $0 }, onExit: { code in
            guard code == 0, let data = out.data(using: .utf8),
                  let payload = try? JSONDecoder().decode(BriefPayload.self, from: data) else {
                done(nil)
                return
            }
            done(payload)
        })
    }

    /// Delivers a brief/handoff to Center's chat, posts one notification (opening chat on click), and optionally speaks it on the voice stage.
    func deliverBrief(_ payload: BriefPayload, slot: String, now: Date = Date(), calendar: Calendar = .current) {
        let md = payload.markdown.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !md.isEmpty else { return }
        msgs.append(Msg(.greenlight, md))
        if !popoverShown() { missed += 1 }
        let isMorning = payload.kind == "morning"
        let title = isMorning ? "\(name): Morning brief" : "\(name): End-of-day handoff"
        let body = payload.headline.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? String(md.prefix(160))
            : payload.headline
        let pk = isMorning ? "morning-brief" : "eod-handoff"
        notify(title: title, body: body, subtitle: nil, reply: false, id: "brief:\(slot)",
               delivery: "banner", pingKind: pk, now: now, calendar: calendar, openChat: true)
        let quietOrAway = ud.bool(forKey: "quiet") || awayHoursConfig.shouldHold(pingKind: pk, at: now, calendar: calendar)
        if speakBriefs && !quietOrAway && !payload.spoken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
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
            return q.inQueue && q.budgetExempt != true && !self.alwaysInterruptSet.contains(pk)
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
                openQueue: Bool = false, openChat: Bool = false, bypassAway: Bool = false, workspaces: [String]? = nil, pingHost: String? = nil) {  // pane: a Basement ping's {wid, pane, ws}, so a click opens that pane, not the inbox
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
        let isAlways = alwaysInterruptSet.contains(pk) || (qIdx.map { questions[$0].budgetExempt == true } == true)
        let overBudget = budget && !isAlways && bannerBudget >= 0 && bannerBudgetUsed(on: budgetNow, calendar: budgetCal) >= bannerBudget
        if let why = asked ?? bannerSuppression(pk, delivery: policy, away: !bypassAway, workspaces: ws, pingHost: pingHost) {
            if asked == nil && why == "away" {  // held for the morning (flushAwayHeld), as it would have been posted
                holdForAway(HeldBanner(questionID: questionID, heldAt: awayClock(), title: title, body: body, subtitle: subtitle, reply: reply, id: bid,
                                       freeform: freeform, pane: pane, pingKind: pk, ts: ts, budget: budget, roundMeta: roundMeta,
                                       workspaces: ws?.isEmpty == false ? ws : nil, pingHost: pingHost, openChat: openChat))
            } else if asked == nil && (why == "quiet" || why == "project") {
                // Quiet and Project suppress the macOS banner without changing whether the item belongs to a round:
                // defer when away hours or an exhausted budget would also hold it; otherwise keep its break reason
                // so turning Quiet off or switching into that project still surfaces urgent items (#650).
                let inAway = !bypassAway && awayHoursConfig.shouldHold(pingKind: pk, at: scheduleNow, calendar: scheduleCal)
                if inAway || overBudget {
                    updateQuestionBanner(at: qIdx, deferred: true, breakWhy: nil)
                } else {
                    let whyBreak = bannerBreakReason(pingKind: pk, subtitle: subtitle, alwaysInterrupt: isAlways, budgetUsed: nil,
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
        let breakWhy = bannerBreakReason(pingKind: pk, subtitle: subtitle, alwaysInterrupt: isAlways, budgetUsed: spentBudgetCount,
                                         budgetTotal: bannerBudget, isPane: pane != nil, nextRound: nextR,
                                         hasRounds: !Self.parseRoundTimes(roundTimes).isEmpty)
        updateQuestionBanner(at: qIdx, deferred: nil, breakWhy: breakWhy)
        let effectiveSubtitle = subtitle ?? breakWhy?.banner
        if let id { activeBannerIDs.insert(id) }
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
        var info: [String: Any] = ["text": body, "bannerID": bid, "openID": UUID().uuidString, "pingKind": pk, "pingTs": ts.timeIntervalSince1970]
        if let effectiveSubtitle { info["subtitle"] = effectiveSubtitle }
        if let r = breakWhy?.banner { info["bannerReason"] = r }
        if let sr = breakWhy?.short { info["bannerShortReason"] = sr }
        if let questionID { info["questionID"] = questionID.uuidString }
        if freeform { info["freeform"] = true }
        if let pane { info["pane"] = pane }
        if let roundMeta { info["round"] = roundMeta }
        if openQueue { info["openQueue"] = true }
        if openChat { info["openChat"] = true }
        if let ws, !ws.isEmpty { info["ws"] = ws }
        if let pingHost, !pingHost.isEmpty { info["pingHost"] = pingHost }
        if session > 0 { info["session"] = session }
        if uitest || unittest { lastBanner = info }  // the banner it would post: uitest clicks it through App.bannerClicked; unittest inspects it
        logNotify(pingKind: pk, shown: true, why: didReplace ? "replaced" : "shown", reply: canReply)
        if selftest || uitest { return }  // fake pings / --uitest / --unittest shouldn't pop banners on the real Mac
        let c = UNMutableNotificationContent()
        c.title = title
        if let effectiveSubtitle { c.subtitle = effectiveSubtitle }
        c.body = body
        c.sound = .default
        if canReply { c.categoryIdentifier = "greenlight" }  // a banner reply goes to the main chat: a second window's has none
        c.userInfo = info
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: bid, content: c, trigger: nil))
    }

    // MARK: DWIM: board commands without a Chief turn (scripts/dwim.py)

    @Published var toasts: [DwimToast] = []
    var toast: DwimToast? { toasts.last }
    var latestUndoableToast: DwimToast? { toasts.last(where: { $0.undoable }) }
    var focusName: String?  // the workspace of the window you were last in (noteFocus): what "park this" means
    var launchWorks: [UUID: DispatchWorkItem] = [:]  // each accepted launch keeps its own grace and Undo
    var toastListeners: [UUID: (DwimToast?) -> Void] = [:]
    var toastExpiry = [UUID: UUID]()
    var plans = DwimPlans()
    func cancelPlans() {
        for text in plans.cancel() { msgs.append(Msg(.you, text)); msgs.append(Msg(.note, "Cancelled before applying.")) }
    }
    static let launchGrace = 5.0, toastFor = 8.0, planDeadline = 1.5
    var dwimJSON: (Any) -> String = { o in (try? JSONSerialization.data(withJSONObject: o)).map { String(decoding: $0, as: UTF8.self) } ?? "{}" }

    /// A board command: dwim.py plans it from the latest scoped snapshot (the grammar plus System One, under a deadline). Direct
    /// actions get an Undo toast and a short spoken line once applied. Anything else, or no answer within planDeadline, goes to Chief;
    /// `otherwise` gets a note for Chief when dwim.py read a board action it wouldn't do on its own (ambiguous, destructive).
    func dwim(_ text: String, source: String, onToast: ((DwimToast?) -> Void)? = nil, otherwise: @escaping (String) -> Void) {
        active()
        let request = plans.begin(text)
        let t0 = Date(), body = dwimJSON(["text": text, "source": source, "focus": focusName ?? "", "pucks": dwimPucks(dwimScopedPucks(pucks, scope()))])
        var out = "", answered = false
        let late = DispatchWorkItem { [weak self] in
            guard let self, self.plans.finish(request), !answered else { return }
            answered = true
            self.log(.greenlight, "dwim", .failed, "no plan in \(Int(Core.planDeadline * 1000)) ms: asked Chief")
            otherwise("")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + Core.planDeadline, execute: late)
        let targetHost = chatHost
        ssh("\(pyCmd(on: targetHost))/dwim.py plan", on: targetHost, stdin: body, onLine: { out += $0 }, onExit: { [weak self] _ in
            guard let self, self.plans.finish(request), !answered else { return }
            answered = true; late.cancel()
            let o = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] ?? [:], ms = Int(Date().timeIntervalSince(t0) * 1000)
            NSLog("dwim: %@ in %d ms (dwim.py %@): %@", o["route"] as? String ?? "no answer", ms, "\(o["ms"] ?? "?")", o["why"] as? String ?? "")
            guard o["route"] as? String == "direct" else {
                let why = o["why"] as? String ?? "no answer"
                self.log(.greenlight, "dwim", .status, "to Chief in \(ms) ms: \(why)")
                let verb = o["verb"] as? String ?? ""  // a board action it read but won't do alone: Chief hears why, and asks or confirms
                return otherwise(verb.isEmpty ? "" : "(Greenlight's fast path read this as \(verb) but didn't do it: \(why). Confirm with the user, or ask which, before acting.)\n")
            }
            self.direct(o, text: text, ms: ms, on: targetHost, onToast: onToast)
        })
    }

    private func direct(_ o: [String: Any], text: String, ms: Int, on targetHost: String, onToast: ((DwimToast?) -> Void)?) {
        let acts = o["actions"] as? [[String: Any]] ?? [], line = o["toast"] as? String ?? "", say = o["say"] as? String ?? line
        msgs.append(Msg(.you, text))  // the chat keeps the record: Chief reads the board, not this
        let pending = o["launch"] as? Bool == true
        let notice = acts.isEmpty ? say : (pending ? "Starting after \(Int(Core.launchGrace)) seconds: \(line)" : "Applying: \(text)") + dwimSkipped(o)
        msgs.append(Msg(.note, notice))
        log(.greenlight, "dwim", .status, "\(o["verb"] as? String ?? "") planned in \(ms) ms: \(notice)")
        if voice.on {
            voice.say(notice)
            if acts.isEmpty && run == nil { voice.show(["kind": "list", "eyebrow": "nothing to do", "title": line, "stat": "", "items": []]) }
        }
        if acts.isEmpty { return show(DwimToast(text: line, runHost: targetHost), for: Core.toastFor, onToast: onToast) }
        if pending {  // an agent can't be un-started: it waits out the grace, and Undo cancels it
            let t = DwimToast(text: line + dwimSkipped(o), pending: true, runHost: targetHost)
            show(t, for: nil, onToast: onToast)
            let w = DispatchWorkItem { [weak self] in
                guard let self else { return }
                guard self.launchWorks.removeValue(forKey: t.id) != nil else { return }  // Undo may have cancelled its grace
                var now = t; now.pending = false; self.show(now, for: nil)
                self.apply(o, text: text, id: t.id, on: targetHost)
            }
            launchWorks[t.id] = w
            DispatchQueue.main.asyncAfter(deadline: .now() + Core.launchGrace, execute: w)
        } else {
            let t = DwimToast(text: "Applying: \(text)", applying: true, runHost: targetHost)
            show(t, for: nil, onToast: onToast)
            apply(o, text: text, id: t.id, on: targetHost)
        }
    }

    private func apply(_ o: [String: Any], text: String, id: UUID, on targetHost: String) {
        var out = ""
        let acts = o["actions"] as? [[String: Any]] ?? []
        let recovery = acts.contains { ["park", "unpark", "hold", "release"].contains($0["verb"] as? String ?? "") }
            ? UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12).lowercased() : nil
        let epoch = chatEpoch
        ssh("\(pyCmd(on: targetHost))/dwim.py apply", on: targetHost, stdin: dwimJSON(["text": text, "source": o["source"] ?? "chat", "actions": acts, "undo": recovery ?? ""]), onLine: { out += $0 }, onExit: { [weak self] code in
            guard let self else { return }
            let r = dwimApplyReply(out, failure: "\(hostDisplayName(targetHost)) didn't answer (exit \(code)); outcome unknown", recovery: recovery)
            let errs = r["errors"] as? [String] ?? [], done = r["done"] as? [String] ?? [], unchanged = r["unchanged"] as? [String] ?? [], undo = r["undo"] as? String
            let line = (done.isEmpty ? "Nothing changed" : errs.isEmpty && unchanged.isEmpty ? (o["toast"] as? String ?? "Done") : "Changed \(done.joined(separator: ", "))") + (done.isEmpty ? "" : dwimSkipped(o))
            let sameChat = self.chatEpoch == epoch
            if sameChat {
                if !done.isEmpty {
                    self.msgs.append(Msg(.note, line))
                    if self.voice.on {
                        self.voice.say(line)
                        if self.run == nil { self.voice.show(["kind": "list", "eyebrow": "done", "title": line, "stat": "",
                                                            "items": done.map { ["label": $0, "detail": ""] }]) }
                    }
                }
                if done.isEmpty && errs.isEmpty { self.msgs.append(Msg(.note, line)); if self.voice.on { self.voice.say(line) } }
                if !errs.isEmpty {
                    self.msgs.append(Msg(.note, "Didn't finish: " + errs.joined(separator: "; ")))
                    if self.voice.on { self.voice.say("That didn't all work: \(errs.count == 1 ? errs[0] : "\(errs.count) failed").") }
                }
            }
            self.log(.greenlight, "dwim", errs.isEmpty ? .action : .failed, "applied in \(r["ms"] ?? "?") ms" + (errs.isEmpty ? "" : ": " + errs.joined(separator: "; ")))
            guard var t = self.toasts.first(where: { $0.id == id }) else { return }
            t.undo = undo; t.failed = !errs.isEmpty; t.applying = false
            t.text = errs.isEmpty ? line : done.isEmpty ? "Didn't finish: \(errs.joined(separator: "; "))" : "\(line) · \(errs.count) failed"
            if t.undoing && undo != nil { t.undoing = false; self.show(t, for: nil); return self.undoToast(id) }  // Undo was pressed before the apply came back
            t.undoing = false
            self.show(t, for: Core.toastFor)
        })
    }

    func show(_ t: DwimToast, for secs: Double?, onToast: ((DwimToast?) -> Void)? = nil) {
        if let onToast { toastListeners[t.id] = onToast }
        toasts = keepingToast(toasts, t)
        toastListeners[t.id]?(t)
        let expiry = UUID(); toastExpiry[t.id] = expiry  // an update without a timer invalidates the old one too
        guard let secs else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + secs) { [weak self] in
            if self?.toastExpiry[t.id] == expiry { self?.removeToast(t.id) }
        }
    }

    private func removeToast(_ id: UUID) { toasts.removeAll { $0.id == id }; toastListeners.removeValue(forKey: id); toastExpiry.removeValue(forKey: id) }

    /// The toast's Undo (and "undo" said in voice mode): cancels a launch still in its grace, or puts the edited goals back.
    func undoToast(_ id: UUID? = nil) {
        guard let target = id ?? latestUndoableToast?.id, var t = toasts.first(where: { $0.id == target }), canBeginDwimUndo(t) else { return }
        if t.pending {
            launchWorks.removeValue(forKey: t.id)?.cancel()
            msgs.append(Msg(.note, "Cancelled: \(t.text)"))
            if voice.on { voice.say("Cancelled.") }
            removeToast(t.id)
            return show(DwimToast(text: "Cancelled", runHost: t.runHost), for: 3)
        }
        guard let u = t.undo else { if t.applying { t.undoing = true; show(t, for: nil) }; return }  // still applying: undone as soon as it's in
        t.undoing = true; show(t, for: nil)
        var out = ""
        let targetHost = t.runHost, epoch = chatEpoch
        ssh("\(pyCmd(on: targetHost))/dwim.py undo \(shellQuote(u))", on: targetHost, onLine: { out += $0 }, onExit: { [weak self] code in
            guard let self else { return }
            let sameChat = self.chatEpoch == epoch
            guard let r = dwimUndoReply(out, Int(code)) else {
                var retry = t; retry.undoing = false; retry.failed = true
                self.show(retry, for: nil)
                if sameChat {
                    self.msgs.append(Msg(.note, "Undo didn't finish. Try Undo again."))
                    if self.voice.on { self.voice.say("Undo didn't finish. Try again.") }
                }
                self.log(.greenlight, "dwim", .failed, "undo failed (exit \(code))")
                return
            }
            let back = r["undone"] as? [String] ?? [], kept = r["kept"] as? [String] ?? []
            let said = r["error"] as? String ?? (back.isEmpty ? "Nothing to undo" : "Undid \(t.text.prefix(1).lowercased() + t.text.dropFirst())")
                + (kept.isEmpty ? "" : ". Left \(kept.joined(separator: ", ")): edited since")
            if sameChat {
                self.msgs.append(Msg(.note, said))
                if self.voice.on { self.voice.say(back.isEmpty ? said : "Undone.") }
            }
            self.log(.greenlight, "dwim", r["error"] == nil ? .action : .failed, said)
            if !kept.isEmpty {
                var retry = t; retry.undoing = false; retry.failed = true
                self.show(retry, for: nil)
                if sameChat { self.msgs.append(Msg(.note, "Undo the newer edit, then try this Undo again.")) }
            } else {
                self.removeToast(t.id)
                self.show(DwimToast(text: said, runHost: targetHost), for: 4)
            }
        })
    }
}

