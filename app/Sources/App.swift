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


/// Set only by runRescanCleanupUnitTests, whose sshOverride stubs every command, so a test run's refresh may issue its cleanup.
/// Not "sshOverride is set": a --uitest hook's override (treesHold) hands every other command to the real ssh.
var rescanCleanupStubbed = false

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, NSSplitViewDelegate, UNUserNotificationCenterDelegate, WKScriptMessageHandler, WKNavigationDelegate, NSMenuItemValidation, NSPopoverDelegate {
    /// A window with chat docked: 480pt of dashboard, a 320pt chat pane and the thin divider between them.
    static let paneMinWidth: CGFloat = 480 + 320 + 1

    /// Widen `w` to at least `minW`, shifted left when that would run past its screen's right edge.
    static func widen(_ w: NSWindow, to minW: CGFloat, display: Bool) {
        guard w.frame.width < minW else { return }
        var f = w.frame
        f.size.width = minW
        if let vf = (w.screen ?? NSScreen.main)?.visibleFrame, f.maxX > vf.maxX { f.origin.x = max(vf.minX, vf.maxX - f.width) }
        w.setFrame(f, display: display)
    }

    var item: NSStatusItem?
    let greenlight = Core()
    let glance = Glance()
    var glancePop: NSPopover?
    var glanceClosedOnIconAt = Date.distantPast
    var checkIn = CheckInTracker()
    private var lastDeskSig = ""
    var timer: Timer?
    var uitestServer: UITestServer?
    // MARK: Session persistence state (methods in WindowGeometry.swift)
    var windowLoaded = false
    var settingsWindowLoaded = false
    var restoringSession = false
    var lastRestoredSession: SessionSnap?
    var lastKeyWindowId: String?
    var preZoomFrames = [ObjectIdentifier: NSRect]()
    var pendingFSHosts = Set<ObjectIdentifier>()
    var pendingMinimize = Set<ObjectIdentifier>()
    var pendingRestoreShare: (host: NSWindow, guest: NSWindow, frame: NSRect)?
    let sessionSaveQ = DispatchQueue(label: "greenlight.sessionsave", qos: .utility)
    var sessionSaveWork: DispatchWorkItem?
    var lastSavedSessionData: Data?
    var sessionSubs = Set<AnyCancellable>()
    var dashStates = [String: [String: Any]]()
    var dashStatesLoaded = false
    var dashStateSaveWork: DispatchWorkItem?
    var lastSavedDashStateData: Data?

    /// Presents a window normally, or keeps it silently in the background (`orderBack`, click-through) under `--uitest`.
    func presentWindow(_ w: NSWindow, activate: Bool = true) {
        // A guest shown on a desktop before still belongs to that Space (.fullScreenAuxiliary doesn't change it), and macOS takes you
        // there once it's up: as its host's child it lives in the host's full-screen Space instead. leaveShare lets it go.
        if let sh = fsShare, w === sh.guest, w.parent !== sh.host { sh.host.addChildWindow(w, ordered: .above) }
        if uitest {
            w.ignoresMouseEvents = true
            if w.parent == nil { w.orderBack(nil) }  // a child is ordered in with its parent: orderBack would take it out of the host's Space
        } else {
            w.makeKeyAndOrderFront(nil)
            if activate { NSApp.activate(ignoringOtherApps: true) }
        }
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        seedCenterPick(ud)
        NotificationCenter.default.addObserver(forName: NSWindow.willCloseNotification, object: nil, queue: .main) { [weak self] in
            if let w = $0.object as? NSWindow, w === self?.window { _ = self?.closeShare(w) }  // Center has no delegate: its close button, as a guest
        }
        for n in [NSWindow.willEnterFullScreenNotification, NSWindow.didEnterFullScreenNotification, NSWindow.willExitFullScreenNotification, NSWindow.didExitFullScreenNotification] {  // the main window has no delegate
            NotificationCenter.default.addObserver(forName: n, object: nil, queue: .main) { [weak self] in ($0.object as? NSWindow).map { w in self?.fullScreen(n, w) } }
        }
        NotificationCenter.default.addObserver(forName: NSWindow.didResizeNotification, object: nil, queue: .main) { [weak self] in  // Center has no delegate
            // a guest dragged by an edge, or fitted to a desktop's visible frame (widen): it's its host's (FloorWindow lets it stay)
            if let sh = self?.fsShare, $0.object as? NSWindow === sh.guest, sh.guest.frame != sh.host.frame { sh.guest.setFrame(sh.host.frame, display: true) }
        }
        for n in [NSWindow.didBecomeKeyNotification, NSWindow.didResignKeyNotification] {  // resign: the tab you were on as you went to the chat
            NotificationCenter.default.addObserver(forName: n, object: nil, queue: .main) { [weak self] in
                ($0.object as? NSWindow).map {
                    self?.noteFocus($0)
                    if n == NSWindow.didBecomeKeyNotification {
                        self?.keepGuestKey($0)
                        self?.noteKeyWindow($0)
                    }
                }
            }
        }
        installSessionObservers()
        // Installed at launch (not lazily in `window`) so relaunch can restore an open Settings pane when starting on Basement/Pipe.
        settingsSub = greenlight.$settingsOpen.dropFirst().receive(on: RunLoop.main).sink { [weak self] _ in
            guard let self else { return }
            if self.greenlight.settingsOpen {
                (self.hintCore ?? self.greenlight).hint = ""
                if !self.restoringSession {
                    self.presentWindow(self.settingsWindow)
                    self.settingsWindow.makeFirstResponder(nil)  // AppKit focuses the search field otherwise
                }
            } else {
                self.cancelShortcutCapture()
                if self.settingsWindowLoaded && self.settingsWindow.isVisible { self.settingsWindow.orderOut(nil) }
            }
        }
        greenlight.scope = { [weak self] in self?.pickScope }
        greenlight.visibleScopes = { [weak self] in self?.openWindowScopes().map(\.scope) ?? [.all] }
        greenlight.ownScope = { [weak self] in self.map { $0.projectScope(for: $0.mainOnly) } ?? .all }
        greenlight.treesProvider = { [weak self] in self?.currentTrees ?? [] }
        greenlight.scopeReady = { [weak self] in self?.isScopeReady ?? true }
        if !uitest {
            greenlight.showDockIcon()
            if greenlight.engine == "openai" { DispatchQueue.global().async { _ = openAIKey() } }  // the login shell it may run, before dictation waits on it (voice mode: Speech.warm)
            Speech.shared.warm()
        }
        signal(SIGPIPE, SIG_IGN)  // an ssh can die between our write and its read
        if !uitest && !unittest {
            let rMux = SshMux()
            sshRpcMux = rMux
            sshMux.onRetire = { [weak self, weak rMux] in
                self?.termBridge.retireAll(primaryHost: host)
                rMux?.retireAll()
            }
            sshMux.startObservers(primaryHost: host)
            sshMux.warm(host)
            rMux.warm(host)
            termBridge.ensure(host)
            if !isLocalHost(host) { termBridge.ensure("local") }
        }
        if !unittest {
            warmTermMetadata()
            warmLocalTmux()
            scheduleStandbyTermWeb(after: uitest ? 0.3 : 1.2)
        }
        Diag.launched(host: host)
        if !uitest && !selftest { offerImport() }  // a self-test must never use up the real one-time offer
        if !uitest {
            let s = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
            s.button?.imagePosition = .imageLeading
            s.button?.font = .monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .regular)
            s.button?.target = self
            s.button?.action = #selector(click)
            s.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
            if let devName { s.button?.toolTip = "Dev copy of the \(devName) workspace" }
            item = s
        }
        greenlight.popoverShown = { [weak self] in NSApp.isActive && self?.chatShown == true }
        greenlight.popChat = { [weak self] in self?.popChat(out: $0) }
        greenlight.openPage = { [weak self] name in  // as the page's own openPage message
            guard let self, name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return }
            self.greenlight.inboxOpen = false
            self.web(showing: "hex").callJS("window.mc && mc.openPage", [name])
            if let w = self.viewWindows["hex"] { self.presentWindow(w, activate: false) } else { self.show() }
        }
        greenlight.openBasement = { [weak self] path in self?.toWorkspace(path, from: self?.window) }
        greenlight.dockWorkspace = { [weak self] name in  // the stage's attach link (#14): the dashboard docks it, and tells the chat
            guard let self, name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return }
            self.web(showing: "hex").callJS("window.mc && mc.dock", [name])
        }
        greenlight.reloadFluid = { [weak self] in self?.loadFluid() }
        greenlight.onActive = { [weak self] in self?.noteCheckInAction() }
        greenlight.onAnswer = { [weak self] q, text, state, why in  // the rows it's about leave "needs you" now, and hear each step
            guard let self else { return }
            let ws = q.targetWorkspaces
            if state == "failed" || state == "stale" {  // waiting again (or closed): the queue's list first, so its row is back with the word, not a tick later
                self.pushDecisionsIfNeeded()
            }
            self.broadcastJS("window.mc && mc.answerState", [["id": q.id.uuidString, "ws": ws, "q": q.text, "text": text, "options": q.options, "state": state,
                                                              "why": why as Any? ?? NSNull()].merging(self.greenlight.hostFields(q)) { $1 }])
        }
        greenlight.unattach = { [weak self] key in
            self?.mainWebs.forEach { $0.callJS("window.mc && mc.undock", [key]) }
        }
        orbMonitor = NSEvent.addLocalMonitorForEvents(matching: .leftMouseDown) { [weak self] e in  // a click brings its window up: put the orbs back on top
            if let self, e.window != nil, e.window !== self.termOrb { self.raiseOrbs() }
            return e
        }
        vimMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] e in
            let paste = e.modifierFlags.intersection([.command, .control, .option, .shift]) == .command
                && { let ch = e.charactersIgnoringModifiers?.lowercased(); return ch == "v" || (Int(e.keyCode) == kVK_ANSI_V && ch?.first?.isASCII != true) }()  // the layout's V; a non-Latin layout's on the V key
            if let self, self.capture == nil, paste, let w = e.window, let c = self.stageUnder(w) { return c.pasteFiles() ? nil : e }  // voice mode's stage: ⌘V of files or an image attaches them
            guard let self, self.capture == nil, let tv = e.window?.firstResponder as? NSTextView,
                  let c = tv.isDescendant(of: self.chat) ? self.greenlight : self.l1s.values.first(where: { tv.isDescendant(of: $0.chat) })?.c else { return e }
            if paste, !c.editingName && !c.inboxOpen && !c.settingsOpen && c.replyingTo == nil, c.pasteFiles() { return nil }  // in the composer only  // ⌘V of files or an image attaches them
            if c.voice.on { return e }  // the stage's quick-type bar (#14): no composer history or vim keys there
            if c.historyKey(e, tv) {  // ↑↓ / ⌃R history and readline keys, ahead of vim (whose ⌃R would be redo)
                guard c.toEnd else { return nil }
                c.toEnd = false
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { [weak w = e.window] in  // caret to the end once the text lands
                    if let tv = w?.firstResponder as? NSTextView { tv.setSelectedRange(NSRange(location: (tv.string as NSString).length, length: 0)) }
                }
                return nil
            }
            guard c.vim else { return e }
            let m = e.modifierFlags.intersection([.command, .control, .option])
            if m.contains(.command) || m.contains(.option) { return e }  // ⌘A, ⌘V… still work
            let esc = e.keyCode == kVK_Escape || (m == .control && e.charactersIgnoringModifiers == "[")
            let passthrough = [kVK_Return, kVK_ANSI_KeypadEnter, kVK_Delete, kVK_ForwardDelete, kVK_Tab,
                               kVK_LeftArrow, kVK_RightArrow, kVK_UpArrow, kVK_DownArrow, kVK_Home, kVK_End]
            if !esc && passthrough.contains(Int(e.keyCode)) { return e }  // Enter still sends
            let k = esc ? "\u{1b}" : m == .control ? "^" + (e.charactersIgnoringModifiers ?? "") : e.characters ?? ""
            return c.vimKeys.key(k, tv) ? nil : e
        }
        pttMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .keyUp]) { [weak self] e in  // push to talk's hold key on the stage (#14)
            guard let self, Int(e.keyCode) == Voice.pttKey else { return e }
            let held = ([self.greenlight] + self.l1s.values.map(\.c)).filter { $0.voice.holding }
            if e.type == .keyUp, !held.isEmpty { held.forEach { $0.voice.pttUp() }; return nil }  // let go wherever the keys went meanwhile
            guard self.capture == nil, e.modifierFlags.intersection([.command, .control, .option, .shift]).isEmpty,
                  let w = e.window, let c = self.stageUnder(w), c.voice.pttOn else { return e }  // stageUnder: never while a text field has the keys
            if e.type == .keyDown { if !e.isARepeat { c.voice.pttDown() } } else { c.voice.pttUp() }
            return nil
        }
        floorMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] e in  // ⌘↑ up a floor (B2 → B1 → L1 → B2), ⌘↓ down, round the loop
            if let self, let panel = self.palettePanel, panel.isVisible, e.window === panel {
                return self.paletteModel.handleKey(e) ? nil : e
            }
            if let self, self.capture == nil {
                let mods = e.modifierFlags.intersection([.command, .control, .option, .shift])
                let ch = e.charactersIgnoringModifiers?.lowercased() ?? ""
                if mods == .command && ch == "j" { self.togglePalette(actionsMode: false); return nil }
                if mods == [.command, .shift] && ch == "p" { self.togglePalette(actionsMode: true); return nil }
            }
            if let self, self.capture == nil, self.greenlight.inboxOpen, e.window === self.window, !(e.window?.firstResponder is NSTextView),
               self.greenlight.inboxKey(e) { return nil }  // the inbox's keys, unless a reply is being typed
            if let self, self.capture == nil, e.keyCode == kVK_Escape, case let v = self.liveVoice, v.on || v.starting,  // Esc leaves live chat, or stops it starting (sheets keep theirs)
               !self.greenlight.settingsOpen, !self.greenlight.inboxOpen { v.stopAll(); return nil }
            guard let self, self.capture == nil, e.modifierFlags.intersection([.command, .control, .option, .shift]) == .command,
                  e.keyCode == kVK_UpArrow || e.keyCode == kVK_DownArrow,
                  let w = e.window, let f = self.floorGo[ObjectIdentifier(w)] else { return e }
            let order = Floors.levels.map(\.0), n = order.count, i = order.firstIndex(of: f.0.at) ?? 0
            f.1(order[(i + (e.keyCode == kVK_UpArrow ? n - 1 : 1)) % n])
            return nil
        }
        hintSink = greenlight.$hint.receive(on: RunLoop.main).sink { [weak self] in guard let self else { return }; self.hint($0, from: self.greenlight); self.adjustTickCadence() }
        runSink = greenlight.$run.receive(on: RunLoop.main).sink { [weak self] _ in self?.adjustTickCadence() }
        startDashboardStreams()
        scheduleTickTimer(interval: 1)
        tick()
        let restoredSnap = selftest ? nil : loadSessionState()
        if let snap = restoredSnap, snap.mainFloor != "greenlight" {
            wantFloor = validTermFloor(snap.mainFloor)
        }
        if devDir == nil && (ud.bool(forKey: "autorun") || hasSavedTermTabs(try? Data(contentsOf: termState(0)))) { _ = termWindow }  // auto-run and restored tabs' alerts live in the Basement's page: load it, hidden. Not in a copy: it never auto-runs
        if let devDir { watchPages(devDir + "/web") }

        if !uitest {
            let un = UNUserNotificationCenter.current()
            un.delegate = self
            if devDir == nil { un.requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in } }  // a copy never posts (notify), so never asks
            let reply = UNTextInputNotificationAction(identifier: "reply", title: "Reply", options: [], textInputButtonTitle: "Send", textInputPlaceholder: "Answer greenlight…")
            un.setNotificationCategories([UNNotificationCategory(identifier: "greenlight", actions: [reply], intentIdentifiers: [])])
            un.getNotificationSettings { s in NSLog("greenlight notifications: authorization %d, alert %d", s.authorizationStatus.rawValue, s.alertSetting.rawValue) }
        }
        greenlight.tailOutbox()
        if macSide { greenlight.tailOutbox(on: "local") }  // this Mac's own scan pings about its workspaces
        rescan()
        if !uitest { hotKey() }
        if !uitest && !selftest { startNetworkReconnect() }
        mainMenu()
        if let snap = restoredSnap {
            restoreSession(snap)
        } else {
            detached.forEach { detach($0) }  // views the user gave their own windows last time
            reopenTermWindows()
            reopenL1s()
            if uitest {
                window.setFrame(NSRect(x: 40, y: 40, width: 1300, height: 900), display: true)
                termWindow.setFrame(NSRect(x: 40, y: 40, width: 1200, height: 800), display: true)
                basement()
            } else {
                greenlight.termOpens == "greenlight" ? show() : basement()  // Settings → Terminal → App opens to
                // Idle-prewarm Greenlight Center's WebView when opening into Basement/Pipe so first ⌘⇧G is instant.
                if !selftest && devDir == nil && greenlight.termOpens != "greenlight" {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in _ = self?.window }
                }
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in self?.scheduleSessionSave() }
        }
        if uitest, let sock = uitestSocketPath {
            let srv = UITestServer(app: self, socketPath: sock)
            uitestServer = srv
            srv.start()
        }
    }

    lazy var chat: NSHostingView<ChatView> = { let h = NSHostingView(rootView: ChatView(c: greenlight)); h.sizingOptions = []; return h }()  // the pane sets the width, SwiftUI fits it
    lazy var settingsHost: NSHostingView<SettingsWindowView> = { let h = NSHostingView(rootView: SettingsWindowView(c: greenlight)); h.sizingOptions = []; return h }()
    /// Settings: its own window, over whichever floor you're on; closing it leaves you there
    lazy var settingsWindow: NSWindow = {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 720), styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                         backing: .buffered, defer: false)
        w.title = "Settings"; w.titleVisibility = .hidden; w.titlebarAppearsTransparent = true
        w.isReleasedWhenClosed = false
        let box = NSView()
        settingsHost.translatesAutoresizingMaskIntoConstraints = false
        box.addSubview(settingsHost)
        NSLayoutConstraint.activate([settingsHost.leadingAnchor.constraint(equalTo: box.leadingAnchor), settingsHost.trailingAnchor.constraint(equalTo: box.trailingAnchor),
                                     settingsHost.topAnchor.constraint(equalTo: box.topAnchor), settingsHost.bottomAnchor.constraint(equalTo: box.bottomAnchor)])
        // 820: Repositories' panes (sidebar, repo list, the detail's tab bar) side by side; every other pane fits in less (#372)
        w.contentView = box; w.minSize = NSSize(width: 820, height: 460)
        w.center(); w.setFrameAutosaveName("settings")  // a frame saved under the old 620 comes back at minSize (test_uitest's ui2)
        NotificationCenter.default.addObserver(forName: NSWindow.willCloseNotification, object: w, queue: .main) { [weak self] _ in
            guard let self else { return }
            self.greenlight.settingsOpen = false
            self.cancelShortcutCapture()
        }
        settingsWindowLoaded = true
        return w
    }()
    lazy var inboxHost: NSHostingView<InboxOverlay> = { let h = NSHostingView(rootView: InboxOverlay(c: greenlight)); h.sizingOptions = []; return h }()
    var settingsSub: AnyCancellable?, inboxSub: AnyCancellable?
    lazy var fluid: WKWebView = makeWeb()
    /// Web views whose page has drawn once (the dashboard's "ready", the terminal's "painted": its restored layout is up). §10.1: a
    /// window shows only after its web view first renders, so it never flashes white or black: until then it's ordered in at alpha 0,
    /// and comes up when the page says so (or after 2 s).
    var paintedWebs = Set<ObjectIdentifier>()
    var paintWaits = [ObjectIdentifier: [() -> Void]]()  // whenPainted's callers, by web view
    func revealOnPaint(_ w: NSWindow, _ web: WKWebView) {
        guard !uitest, !w.isVisible, !paintedWebs.contains(ObjectIdentifier(web)) else { return }
        w.alphaValue = 0
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self, weak w] in if let w, w !== self?.rideTo { w.alphaValue = 1 } }  // a page that never says ready still shows; a ride shows its own level at its end
    }
    func painted(_ web: WKWebView) {
        paintedWebs.insert(ObjectIdentifier(web))
        DispatchQueue.main.async { [weak self] in self?.flushPaintWaits(ObjectIdentifier(web)) }
        guard let w = web.window, w.alphaValue < 1, w !== rideTo else { return }  // the level a ride is bringing in: the ride shows it, at its end
        DispatchQueue.main.async { [weak w] in w?.alphaValue = 1 }  // the next turn of the run loop: the page's first frame is up
    }
    /// `f` once `web` has drawn (now, if it has), or after `within` seconds: a ride's picture of a cold Basement waits for it.
    func whenPainted(_ web: WKWebView?, within: Double, _ f: @escaping () -> Void) {
        guard let web, !uitest, !paintedWebs.contains(ObjectIdentifier(web)) else { return f() }
        let id = ObjectIdentifier(web)
        paintWaits[id, default: []].append(f)
        DispatchQueue.main.asyncAfter(deadline: .now() + within) { [weak self] in self?.flushPaintWaits(id) }
    }
    func flushPaintWaits(_ id: ObjectIdentifier) { (paintWaits.removeValue(forKey: id) ?? []).forEach { $0() } }
    func makeWeb() -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.userContentController.add(self, name: "mc")  // dashboard.html → app: ready, page
        UITestServer.installErrorCollector(cfg)
        let v = CenterWeb(frame: .zero, configuration: cfg)
        Diag.track(v)
        v.navigationDelegate = self
        // The canvas, not white or black, while the page repaints during a divider drag or resize (§10.1).
        v.setValue(false, forKey: "drawsBackground")
        v.underPageBackgroundColor = dsDynamic(DS.Palette.bgCanvas)
        return v
    }

    /// A Center page that hears at once when the keys leave it (a click in the chat composer): WebKit's window `blur` reaches
    /// the page only later, and a redraw in between would focus() the ringed hex, and WebKit would take the keys back for
    /// it (dashboard.html keysAway). Until the page has run keysLeft, its CenterWindow won't hand it the keys.
    final class CenterWeb: WKWebView {
        private(set) var leaving = 0  // keysLeft calls the page hasn't run yet
        private var leavingGen: UInt64 = 0
        func resetLeaving() { leavingGen &+= 1; leaving = 0 }
        override func resignFirstResponder() -> Bool {
            guard super.resignFirstResponder() else { return false }
            let gen = leavingGen
            leaving += 1
            callJS("window.keysLeft") { [weak self] _, _ in
                guard let self, self.leavingGen == gen else { return }
                self.leaving = max(0, self.leaving - 1)
            }  // run, or failed (no page, a crash): done either way
            return true
        }
    }
    /// The window of a Center with a chat composer (the main one, an L1): a CenterWeb that hasn't heard the keys left yet
    /// doesn't get them back. WebKit's makeFirstResponder for a focus() made before then would take them from the
    /// composer (refusing in becomeFirstResponder is too late: the composer has resigned, and the window keeps them).
    final class CenterWindow: FloorWindow {
        override func makeFirstResponder(_ r: NSResponder?) -> Bool {
            if let web = r as? CenterWeb, web.leaving > 0, firstResponder !== web { return false }  // ponytail: a page that never answers keeps it refusing; reset on its reload if that bites
            return super.makeFirstResponder(r)
        }
    }

    // MARK: views in their own windows (agents), so each can live on any display; the hive stays in the main window

    static let viewTitles = ["agents": "Agents"]
    var detached = ud.stringArray(forKey: "detached")?.filter { viewTitles[$0] != nil } ?? [] { didSet { ud.set(detached, forKey: "detached") } }
    var viewWindows = [String: NSWindow]()
    var mainWebs: [WKWebView] { [fluid] + viewWindows.values.compactMap { $0.contentView as? WKWebView } }  // the main window's pick, chat and lit hexes
    var webs: [WKWebView] { mainWebs + l1s.values.map(\.web) }
    func broadcastJS(_ fn: String, _ args: [Any] = []) { webs.forEach { $0.callJS(fn, args) } }
    func broadcastRawJSON(_ fn: String, _ payload: ValidatedJSON) { webs.forEach { $0.callJSRawJSON(fn, payload) } }

    // Cancelable in-flight read-only RPC processes keyed by "<webId>:<op>", with per-key monotonic token ordering.
    private var rpcProcs = [String: (token: Int, proc: Process)]()
    private var rpcLatestToken = [String: Int]()
    private var rpcSeq = 0
    func beginCancelableRPC(_ key: String) -> Int {
        rpcSeq &+= 1
        rpcLatestToken[key] = rpcSeq
        if let prev = rpcProcs.removeValue(forKey: key), prev.proc.isRunning { prev.proc.terminate() }  // a Process that never launched throws on terminate()
        return rpcSeq
    }
    func trackCancelableRPC(_ key: String, token: Int, proc: Process) {
        guard rpcLatestToken[key] == token else { if proc.isRunning { proc.terminate() }; return }
        rpcProcs[key] = (token, proc)
    }
    func isCurrentRPC(_ key: String, token: Int) -> Bool {
        rpcLatestToken[key] == token
    }
    func finishCancelableRPC(_ key: String, token: Int) {
        if rpcProcs[key]?.token == token { rpcProcs.removeValue(forKey: key) }
    }
    /// The webview that shows a view: its own window if it has one, else the main window.
    func web(showing v: String) -> WKWebView { viewWindows[v]?.contentView as? WKWebView ?? fluid }

    func detach(_ v: String, present: Bool = true) {
        guard let title = App.viewTitles[v] else { return }
        if let w = viewWindows[v] { if present { w.makeKeyAndOrderFront(nil) }; return }
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: v == "agents" ? 960 : 1000, height: 640),
                         styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        w.title = title
        w.backgroundColor = dsDynamic(DS.Palette.bgCanvas)  // §10.1: the canvas, never black
        w.isReleasedWhenClosed = false
        w.minSize = NSSize(width: 320, height: 160)
        w.delegate = self
        let web = makeWeb()
        w.contentView = web
        if let u = page("dashboard") {
            web.loadFileURL(withWin(u, "view:\(v)"), allowingReadAccessTo: u.deletingLastPathComponent())
        }
        if !w.setFrameUsingName("view-" + v) { w.center() }
        w.setFrameAutosaveName("view-" + v)
        viewWindows[v] = w
        if !detached.contains(v) { detached.append(v) }
        if present { w.makeKeyAndOrderFront(nil) }
        pushMode()
        scheduleSessionSave()
    }

    /// The chat whose voice-mode stage has the keys in window w: the stage itself (its web view) or nothing in particular
    /// (the window), never a text field or another pane (a terminal's ⌘V is its own), nor a pane that's hidden. Its sheets (Settings, the inbox) aren't the stage.
    func stageUnder(_ w: NSWindow) -> Core? {
        let r = w.firstResponder
        return ([(chat as NSView, greenlight)] + l1s.values.map { ($0.chat as NSView, $0.c) }).first { v, c in
            c.voice.on && !c.settingsOpen && !c.inboxOpen && v.window === w && !v.isHiddenOrHasHiddenAncestor && !v.visibleRect.isEmpty
                && (r === w || ((r as? NSView).map { $0.isDescendant(of: v) && !($0 is NSTextView) } ?? false))
        }?.1
    }
    /// Closing a view's window hands the view back to the main window.
    func attach(_ v: String) {
        guard let w = viewWindows.removeValue(forKey: v) else { return }
        if let web = w.contentView as? WKWebView {
            let id = ObjectIdentifier(web)
            readyDash.remove(id); waitingDash.remove(id); paintedWebs.remove(id)
            web.configuration.userContentController.removeScriptMessageHandler(forName: "mc")  // it retains self
        }
        detached.removeAll { $0 == v }
        let oid = ObjectIdentifier(w); preZoomFrames[oid] = nil; preFullScreen[oid] = nil
        w.orderOut(nil)
        pushMode()
        removeDashState(key: "view:\(v)")
        scheduleSessionSave()
    }

    func modeJSON(for web: WKWebView) -> String {
        if let v = viewWindows.first(where: { $0.value.contentView === web })?.key { return #"{"only":"\#(v)"}"# }
        return #"{"away":[\#(viewWindows.keys.map { "\"\($0)\"" }.joined(separator: ","))]}"#
    }
    var picked: [String] = []  // one Chief, one set of lit hexes: every window shows the same, a window that (re)loads gets them too
    var pickOpen = false  // and whether the lone lit hex's card opens (System One was sure, or the reply named it)
    func pick(_ names: [String], open: Bool = false) {
        picked = names.reduce(into: []) { if !$0.contains($1) { $0.append($1) } }
        pickOpen = open
        webs.forEach(pushPicks)
    }
    /// One Chief for every window: it's told which one you were last in (a terminal's tab, the dashboard's open workspace), so
    /// "this one" or "merge it" means that workspace. The chat window itself doesn't count.
    func noteFocus(_ w: NSWindow) {
        guard !(chatWindowLoaded && w === chatWindow), !l1s.values.contains(where: { $0.chatWin === w }), let web = w.contentView as? WKWebView ?? webs.first(where: { $0.window === w }) else { return }
        let id = termWins.first { $0.value === w }?.key
        // a second Greenlight Center window tells only its own Chief; a terminal (every project) tells them all
        let cores = l1s.values.first { $0.w === w }.map { [$0.c] } ?? (id != nil ? [greenlight] + l1s.values.map(\.c) : [greenlight])
        web.evaluateJavaScript(id != nil ? "JSON.stringify(window.term && term.focusInfo && term.focusInfo())" : "JSON.stringify(window.mc && mc.focus && mc.focus())") { [weak self] r, _ in  // safety-ok: constant expressions only
            guard let self else { return }
            let o = ((r as? String).flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) } as? [String: Any]) ?? [:]
            let line = focusLine(terminal: id, project: id.flatMap { self.floors[$0]?.project } ?? "", o)
            let at = id != nil ? ("path", o["path"] as? String) : ("name", o["page"] as? String)  // DWIM's "this": that window's workspace
            let name = at.1.flatMap { k in self.greenlight.pucks.first { $0[at.0] as? String == k }?["name"] as? String }
            cores.forEach { $0.focusName = name }
            guard cores.contains(where: { $0.focus != line }) else { return }
            cores.forEach { $0.focus = line }
            guard cores[0] === self.greenlight else { return }
            let key = id != nil ? ("path", o["path"] as? String) : ("name", o["page"] as? String)  // voice mode: the stage follows you
            if let k = key.1, let p = self.greenlight.pucks.first(where: { $0[key.0] as? String == k }) { self.greenlight.voice.show(workspaceSpec(p)) }
        }
    }
    func pushPicks(_ web: WKWebView) {
        web.callJS("window.mc && mc.pick", [l1(web)?.picked ?? picked, l1(web)?.pickOpen ?? pickOpen])
    }
    func pushMode() { webs.forEach { $0.callJSRawJSON("window.mc && mc.mode", modeJSON(for: $0)) } }
    lazy var window: NSWindow = {
        let w = CenterWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800), styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
        w.title = greenlight.name
        w.backgroundColor = dsDynamic(DS.Palette.bgCanvas)  // §10.1: the canvas, never black
        w.titleVisibility = .hidden  // the floor bar says Center; the title stays for the Window menu and Mission Control
        w.isReleasedWhenClosed = false  // the close button hides it; the menubar icon, Dock or ⌃⌥M bring it back
        w.minSize = centerMinSize
        w.animationBehavior = greenlight.rideTime > 0 ? .default : .none
        l1Floor.at = "greenlight"; syncL1()
        let go: (String) -> Void = { [unowned self] f in  // down from Greenlight: the Basement or the Pipe
            floorDown(f, from: fluid); down(from: window) }  // fluid: the Basement follows it even when it's hidden (upstairs false)
        floorGo[ObjectIdentifier(w)] = (l1Floor, go)
        floorBar(w, Floors(s: l1Floor, look: greenlight.chromeLook, pick: { [unowned self] in l1Pick() }, go: go))
        let root = NSView()  // the dashboard and its overlays, left of the chat
        for v in [fluid, inboxHost] as [NSView] {
            v.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(v)
            NSLayoutConstraint.activate([v.leadingAnchor.constraint(equalTo: root.leadingAnchor), v.trailingAnchor.constraint(equalTo: root.trailingAnchor),
                                         v.topAnchor.constraint(equalTo: root.topAnchor), v.bottomAnchor.constraint(equalTo: root.bottomAnchor)])
        }
        inboxHost.isHidden = true
        inboxSub = greenlight.$inboxOpen.receive(on: RunLoop.main).sink { [weak self] open in
            guard let self, self.inboxHost.isHidden == open else { return }
            self.inboxHost.isHidden = !open
            if open && !self.restoringSession { self.window.makeFirstResponder(self.inboxHost) }
        }
        split.isVertical = true
        split.dividerStyle = .thin
        split.delegate = self
        split.addArrangedSubview(root)
        split.addArrangedSubview(chatSlot)
        split.setHoldingPriority(.defaultLow, forSubviewAt: 0)  // a window resize goes to the dashboard
        split.setHoldingPriority(.defaultLow + 1, forSubviewAt: 1)
        for (v, w, pr) in [(root, 480, NSLayoutConstraint.Priority.defaultHigh + 1), (chatSlot, 320, .defaultHigh)] as [(NSView, CGFloat, NSLayoutConstraint.Priority)] {
            let k = v.widthAnchor.constraint(greaterThanOrEqualToConstant: w); k.priority = pr; k.isActive = true  // a window too narrow for both: the chat gives
        }
        w.contentView = split
        split.layoutSubtreeIfNeeded()
        split.setPosition(split.bounds.width - 440, ofDividerAt: 0)
        if !uitest { split.autosaveName = "chatSplit" }  // restores a dragged divider over the default; AppKit keeps it where --uitest's ud can't remove it
        loadFluid()
        if !uitest {  // AppKit keeps frames in the binary's own domain (never --uitest's ud), and --uitest sets window's frame on launch
            if w.setFrameUsingName("main") { onScreen(w) } else { w.center() }
            w.setFrameAutosaveName("main")
        }
        if let saved = lastRestoredSession?.windows.first(where: { $0.id == "main" }) {
            let f = restoredWindowFrame(saved.frame.nsRect, minSize: w.minSize, screens: NSScreen.screens.map(\.visibleFrame))
            w.setFrame(f, display: false)
            preZoomFrames[ObjectIdentifier(w)] = f
        }
        windowLoaded = true
        return w
    }()

    /// A dev copy: reload a page when dev.py lays down a new one (the Swift takes a rebuild, and dev.py relaunches us after it).
    var pageTimes = [String: Date](), pageTimer: Timer?
    func watchPages(_ dir: String) {
        func times() -> [String: Date] {
            var t = [String: Date]()
            for f in (try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [] where !f.hasPrefix(".") {
                t[f] = (try? FileManager.default.attributesOfItem(atPath: dir + "/" + f))?[.modificationDate] as? Date
            }
            return t
        }
        pageTimes = times()
        pageTimer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] _ in
            guard let self else { return }
            let now = times(), moved = Set(now.filter { self.pageTimes[$0.key] != $0.value }.keys)
            self.pageTimes = now
            if moved.contains("dashboard.html") { self.webs.forEach { $0.reloadFromOrigin() } }
            if moved.contains("stage.html") { ([self.greenlight] + self.l1s.values.map(\.c)).filter { $0.voice.on }.forEach { $0.voice.stageWeb.reloadFromOrigin() } }
            if !moved.subtracting(["dashboard.html", "stage.html"]).isEmpty {
                self.termWebs.forEach { $0.reloadFromOrigin() }
                if self.standbyTermWeb != nil { self.discardStandbyTermWeb(); self.scheduleStandbyTermWeb(after: 0.4) }
            }  // terminal.html, or a script of its
        }
    }

    private func withWin(_ u: URL, _ key: String) -> URL {
        var q = URLComponents(url: u, resolvingAgainstBaseURL: true)
        q?.queryItems = [.init(name: "win", value: key)]
        return (q?.url?.isFileURL == true ? q?.url : nil) ?? u
    }

    func loadFluid(_ into: WKWebView? = nil) {
        let targetWeb = into ?? fluid, s = greenlight.fluidURL.trimmingCharacters(in: .whitespaces)
        let winKey = dashStateKey(for: targetWeb) ?? "main"
        if s.isEmpty, let u = page("dashboard") {
            targetWeb.loadFileURL(withWin(u, winKey), allowingReadAccessTo: u.deletingLastPathComponent())
        } else if s.hasPrefix("http://") || s.hasPrefix("https://"), let u = URL(string: s) {
            targetWeb.load(URLRequest(url: u))
        } else if !s.isEmpty {
            let u = URL(fileURLWithPath: (s as NSString).expandingTildeInPath)
            targetWeb.loadFileURL(withWin(u, winKey), allowingReadAccessTo: u.deletingLastPathComponent())
        }
    }

    // MARK: dashboard data (dash.py where greenlight runs, plus the local Mac)

    var rescanning = false
    var serverFrameAt = Date.distantPast, localFrameAt = Date.distantPast  // each stream's last good frame (or its start)
    var dashSnapObj: [String: Any]?  // newest validated snapshot (merged across server + local Mac)
    var serverSnapObj: [String: Any]?, localSnapObj: [String: Any]?
    var repoHosts = [String: RepoHostInfo]()  // per-repo host preference & resolved target ("server" | "mac")
    var snapHostByName = [String: String](), snapHostByPath = [String: String]()
    var treeHostByName = [String: String](), treeHostByPath = [String: String]()
    var cachedWsHostByPath: [String: String] = (ud.dictionary(forKey: "wsHostByPathCache") as? [String: String]) ?? [:]
    var wsHostByName = [String: String](), wsHostByPath = [String: String]()  // rebuilt from merged trees + snapshots
    var localScanned = false
    var initialServerTreesDone = false, initialLocalTreesDone = isLocalHost(host)

    private func rebuildWorkspaceHostIndex() {
        let fresh = snapHostByPath.merging(treeHostByPath) { _, t in t }  // native trees win over snapshots
        let startupPending = !initialServerTreesDone || !initialLocalTreesDone
        let byPath = startupPending ? cachedWsHostByPath.merging(fresh) { _, f in f } : fresh
        wsHostByPath = byPath
        wsHostByName = snapHostByName.merging(treeHostByName) { _, t in t }
        if byPath != cachedWsHostByPath {
            cachedWsHostByPath = byPath
            ud.set(byPath, forKey: "wsHostByPathCache")
        }
    }

    func workspaceHost(name: String? = nil, path: String? = nil, fallback: String? = nil) -> String {
        if let path, let h = wsHostByPath[path] ?? cachedWsHostByPath[path] { return h }
        if let name, let h = wsHostByName[name] { return h }
        return fallback ?? greenlight.chatHost
    }

    func paneTarget(_ ws: String) -> (host: String, cwd: String)? {
        guard let at = paneWhere(ws) else { return nil }
        if !ws.hasPrefix("@"), !at.cwd.isEmpty, let h = wsHostByPath[at.cwd] ?? cachedWsHostByPath[at.cwd] { return (h, at.cwd) }
        return at
    }

    func mergeRepoHosts(_ incoming: [String: RepoHostInfo]) {
        repoHosts = mergeRepoHostMaps(repoHosts, incoming)
        syncHostForActiveWindows(clearOnChange: false)
        ensureLocalDashIfNeeded()
    }

    func updateRepoHost(_ repo: String, _ info: RepoHostInfo, clearOnChange: Bool = true) {
        repoHosts = setRepoHostInMap(repoHosts, repo: repo, info: info)
        syncHostForActiveWindows(clearOnChange: clearOnChange)
        ensureLocalDashIfNeeded()
    }

    func removeRepoHost(_ repo: String, forgePath: String? = nil) {
        var next = repoHosts
        next.removeValue(forKey: repo)
        if let fp = forgePath, !fp.isEmpty { next.removeValue(forKey: fp) }
        repoHosts = next
        syncHostForActiveWindows(clearOnChange: false)
        ensureLocalDashIfNeeded()
    }

    private func effectiveProjList() -> [[String: Any]] {
        projList.isEmpty ? buildProjectList(saved: savedProjects, trees: [], dark: isDark, fallback: true) : projList
    }

    private func canSyncSilently(_ c: Core) -> Bool {
        !initialServerTreesDone || !initialLocalTreesDone || (c.run == nil && !c.msgs.contains { $0.role == .you })
    }

    private func syncHostForActiveWindows(clearOnChange: Bool) {
        let list = effectiveProjList(), saved = savedProjects
        let mainTarget = resolveProjectHost(only: l1Only ?? mainOnly, projList: list, savedProjects: saved, repoHosts: repoHosts)
        if clearOnChange && mainTarget != greenlight.chatHost {
            let label = projectChip(only: mainOnly, projList: list, projectsLoaded: true).text
            greenlight.switchProject(to: mainTarget, label: label)
        } else if !clearOnChange && canSyncSilently(greenlight) {
            greenlight.syncChatHost(mainTarget)
        }
        for l in l1s.values {
            let target = resolveProjectHost(only: live(l.only) ?? l.only, projList: list, savedProjects: saved, repoHosts: repoHosts)
            if clearOnChange && target != l.c.chatHost {
                let label = projectChip(only: l.only, projList: list, projectsLoaded: true).text
                l.c.switchProject(to: target, label: label)
            } else if !clearOnChange && canSyncSilently(l.c) {
                l.c.syncChatHost(target)
            }
        }
    }

    private func indexSnapshotHosts(_ obj: [String: Any], fallbackHost: String) {
        var byName = [String: String](), byPath = [String: String]()
        for p in obj["pucks"] as? [[String: Any]] ?? [] where p["nativeHost"] as? Bool != false {
            let h = (p["_runHost"] as? String) ?? fallbackHost
            if let n = p["name"] as? String, !n.isEmpty { byName[n] = h }
            if let path = p["path"] as? String, !path.isEmpty { byPath[path] = h }
        }
        for t in obj["trees"] as? [[String: Any]] ?? [] where t["nativeHost"] as? Bool != false {
            let h = (t["_runHost"] as? String) ?? fallbackHost
            if let path = t["path"] as? String, !path.isEmpty, byPath[path] == nil { byPath[path] = h }
            if t["main"] as? Bool != true, let n = t["name"] as? String, !n.isEmpty, byName[n] == nil { byName[n] = h }
        }
        snapHostByName = byName
        snapHostByPath = byPath
        rebuildWorkspaceHostIndex()
    }

    /// A round counts what the board and the outboxes hold: every host's snapshot is in (the server's and, macSide, this Mac's),
    /// each outbox has replayed its backlog, and narrowed windows have loaded their project list (Core.deskReady).
    var deskInputsReady: Bool {
        (!hasNarrowedOpenWindow || projectsLoaded)
            && Core.deskInputsReady(hostLocal: isLocalHost(host), macSide: macSide, serverBoard: serverSnapObj != nil, localBoard: localSnapObj != nil,
                                    serverOutbox: greenlight.outboxReplayed(host), localOutbox: greenlight.outboxReplayed("local"),
                                    reconciled: greenlight.sendsReconciled)
    }

    private func publishDashSnap(heartbeat: Bool = false) {
        Diag.enter("publishDashSnap"); defer { Diag.leave() }
        let dual = !isLocalHost(host) && localSnapObj != nil
        let obj: [String: Any], js: ValidatedJSON
        let compact = heartbeat && dashSnapObj != nil
        if compact, var current = dashSnapObj {
            let source = dual
                ? mergedDashboardMetadata(serverSnapObj, localSnapObj, primaryHost: host, secondaryHost: "local")
                : serverSnapObj ?? localSnapObj ?? [:]
            var patch = [String: Any]()
            for key in ["ts", "usage", "hostMetrics", "halves"] {
                current[key] = source[key]
                patch[key] = source[key]
            }
            guard let encoded = encodeJSONLiteral(patch) else { return }
            obj = current
            js = encoded
            dashSnapJSON = nil  // a newly ready window must replay the updated full object
        } else {
            let full = dual
                ? mergeSnapshots(serverSnapObj, localSnapObj, primaryHost: host, secondaryHost: "local")
                : serverSnapObj ?? localSnapObj
            guard let full, let encoded = encodeJSONLiteral(full) else { return }
            obj = full
            js = encoded
            indexSnapshotHosts(obj, fallbackHost: host)
            dashSnapJSON = js
        }
        dashSnapObj = obj
        greenlight.updateUsageCaps(obj["usage"] as? [[String: Any]])
        let snapMetrics = hostMetricsOf(serverSnapObj, !isLocalHost(host) ? localSnapObj : nil, primaryHost: host, secondaryHost: "local")
        syncHostMetrics(snapMetrics, pushToTerm: true)
        // nil means the rows did not change. An empty array still clears every consumer.
        let rows = compact ? nil : (obj["pucks"] as? [[String: Any]] ?? [])
        let taskRows = compact ? nil : (obj["tasks"] as? [[String: Any]] ?? [])
        updateDashboardWork(rows)
        syncGlance(pucks: rows, usage: obj["usage"] as? [[String: Any]], tasks: taskRows, refreshPucks: rows != nil)
        if rows != nil && (greenlight.inboxOpen || glancePop?.isShown == true) { greenlight.objectWillChange.send() }
        for w in webs where readyDash.contains(ObjectIdentifier(w)) {
            let id = ObjectIdentifier(w)
            if !compact || isWebVisible(w) {
                dirtyDashWebs.remove(id)
                w.callJSRawJSON(compact ? "window.mc && mc.heartbeat" : "window.mc && mc.update", js)
            } else {
                dirtyDashWebs.insert(id)
            }
        }
    }

    /// Applies freshly fetched usage from `sourceHost` to both Center and Basement caches and republishes immediately.
    /// Returns the merged usage list now live for the requesting surface (Basement when `forTerminal`, else Center).
    @discardableResult func applyUsageUpdate(_ freshUsage: [[String: Any]], from sourceHost: String, forTerminal: Bool = false) -> [[String: Any]] {
        let onSecondary = isLocalHost(sourceHost) && !isLocalHost(host)
        var updatedSnap = false, updatedTrees = false
        if onSecondary {
            if var snap = localSnapObj { snap["usage"] = freshUsage; localSnapObj = snap; updatedSnap = true }
            if var trees = localTreesObj { trees["usage"] = freshUsage; localTreesObj = trees; updatedTrees = true }
        } else {
            if var snap = serverSnapObj { snap["usage"] = freshUsage; serverSnapObj = snap; updatedSnap = true }
            if var trees = serverTreesObj { trees["usage"] = freshUsage; serverTreesObj = trees; updatedTrees = true }
        }
        if serverSnapObj != nil || localSnapObj != nil {
            publishDashSnap(heartbeat: true)
        } else {
            greenlight.updateUsageCaps(freshUsage)
            glance.update(usage: freshUsage, asked: askedWorkspaces)
        }
        if serverTreesObj != nil || localTreesObj != nil {
            publishTrees()
        }
        let dashUsage = updatedSnap ? (dashSnapObj?["usage"] as? [[String: Any]]) : nil
        let treesUsage = updatedTrees ? (lastTreesObj?["usage"] as? [[String: Any]]) : nil
        return (forTerminal ? (treesUsage ?? dashUsage) : (dashUsage ?? treesUsage)) ?? freshUsage
    }

    private var usageResetGate = UsageResetGate()

    /// Executes a confirmed on-demand subscription usage reset via `dash.py usage-reset` on the owning host (issue 701).
    func runUsageReset(_ b: [String: Any], from web: WKWebView?, forTerminal: Bool, fallbackHost: String) {
        let replyFn = forTerminal ? "window.term && term.usageResetResult" : "window.mc && mc.usageResetResult"
        let provider = (b["provider"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let sub = (b["subscription"] as? String ?? "default").trimmingCharacters(in: .whitespacesAndNewlines)
        guard isValidUsageToken(provider), sub == "default" || isValidUsageToken(sub) else {
            web?.callJS(replyFn, [["ok": false, "status": "failed", "uncertain": false,
                                   "provider": provider, "subscription": sub,
                                   "message": "Invalid provider or subscription identifier."]])
            return
        }
        var reqBody = [String: Any]()
        if let cid = b["creditId"] as? String, isValidResetToken(cid) { reqBody["credit_id"] = cid }
        if let idem = b["idempotencyKey"] as? String, isValidResetToken(idem) { reqBody["idempotency_key"] = idem }
        let bodyJSON: String = {
            guard !reqBody.isEmpty, let data = try? JSONSerialization.data(withJSONObject: reqBody),
                  let str = String(data: data, encoding: .utf8) else { return "{}" }
            return str
        }()
        let explicitHost = b["host"] as? String
        let serverUsage = (serverSnapObj?["usage"] as? [[String: Any]]) ?? (serverTreesObj?["usage"] as? [[String: Any]])
        let localUsage = (localSnapObj?["usage"] as? [[String: Any]]) ?? (localTreesObj?["usage"] as? [[String: Any]])
        let h = resolveUsageHost(
            provider: provider, explicit: explicitHost,
            serverUsage: serverUsage, localUsage: localUsage,
            primaryHost: host, fallbackHost: fallbackHost
        )
        guard let gateKey = usageResetGate.begin(host: h, provider: provider, subscription: sub) else {
            web?.callJS(replyFn, [["ok": false, "status": "failed", "uncertain": false,
                                   "provider": provider, "subscription": sub,
                                   "message": "A usage reset is already in progress for this subscription."]])
            return
        }
        greenlight.active()
        var out = ""
        ssh("\(pyCmd(on: h))/dash.py usage-reset \(shellQuote(provider)) \(shellQuote(sub))", on: h, stdin: bodyJSON,
            onLine: { out += $0 }, onExit: { [weak self, weak web] code in
            self?.usageResetGate.end(gateKey)
            let parsed = out.hasPrefix("{") ? out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            if var obj = parsed, JSONSerialization.isValidJSONObject(obj) {
                if let fresh = obj["usage"] as? [[String: Any]], let self {
                    obj["usage"] = self.applyUsageUpdate(fresh, from: h, forTerminal: forTerminal)
                }
                web?.callJS(replyFn, [obj])
            } else {
                let hostLabel = hostDisplayName(h)
                let fallback: [String: Any] = [
                    "ok": false, "status": "uncertain", "uncertain": true,
                    "provider": provider, "subscription": sub,
                    "message": "Reset outcome is uncertain: couldn't reach \(hostLabel) to confirm whether the reset completed (exit \(code)). Check your usage before trying again.",
                ]
                web?.callJS(replyFn, [fallback])
            }
        })
    }

    /// A fresh greenlight scan, at launch and from the footer's ↻; the stream picks up the new last.json.
    func rescan() {
        guard !rescanning else { return }
        rescanning = true
        greenlight.log(.greenlight, "Greenlight", .action, "rescanning every workspace")
        restartSilentStreams()
        let h = host
        ssh("\(py)/greenlight.py scan >/dev/null", onExit: { [weak self] code in
            self?.greenlight.acted("Greenlight", "rescan", code, "", tell: false)  // the board, not a workspace: nothing for Chief
            DispatchQueue.main.async {
                self?.rescanning = false; self?.broadcastJS("window.mc && mc.rescanned", [code])
                self?.termWebs.forEach { $0.callJS("window.term && term.rescanned", [code]) }; self?.wantTrees(.action, only: .server)  // the Basement's footer: its ↻ stops, the new scan time follows
                if code == 0 { self?.cleanupOnRescan(on: h) }
            }
        })
        // the Mac's scan isn't waited on: the page waits for its scan time to move (or 15 s past the server's), its failure shows as its scan_error
        if macSide {
            localScanned = true
            scanThenCleanUpLocal()
        }
    }

    /// The Mac's own refresh, not waited on: its scan, then (if it worked) its cleanup.
    private func scanThenCleanUpLocal() {
        ssh("\(pyCmd(on: "local"))/greenlight.py scan >/dev/null", on: "local", onExit: { [weak self] code in
            if code == 0 { DispatchQueue.main.async { self?.cleanupOnRescan(on: "local") } }
        })
    }

    /// A refresh deletes finished workspaces too: cleanup.py apply --rescan (all of its checks; skipped during a tick), after its own scan
    /// so the two never race, not waited on, so the spinner doesn't wait and a cleanup error can't fail the refresh. The board drops a
    /// deleted workspace from the live list by itself; the Basement's trees are pushed again once it's done.
    /// Never from a test run or a dev copy (scripts/dev.py: the real state): they would delete the machine's real workspaces.
    private func cleanupOnRescan(on h: String) {
        guard rescanCleanupStubbed || (!uitest && !selftest && devDir == nil) else { return }
        ssh("\(pyCmd(on: h))/cleanup.py apply --rescan >/dev/null 2>&1", on: h, onExit: { [weak self] _ in
            DispatchQueue.main.async { self?.wantTrees(.action, only: treesSide(of: h)) }
        })
    }

    /// Refresh restarts a stream that sent no snapshot for 30 s (a hung ssh, a dash.py that only errs; a healthy one sends every ~8 s): its onExit starts it again.
    private func restartSilentStreams() {
        let quiet: (Date) -> Bool = { Date().timeIntervalSince($0) > 30 }
        if quiet(serverFrameAt), let p = dashProc, p.isRunning { p.terminate() }
        if quiet(localFrameAt), let p = localDashProc, p.isRunning { p.terminate() }
    }

    var dashProc: Process?, localDashProc: Process?
    var dashSnapJSON: ValidatedJSON?
    var serverStreamState = DashStreamState(), localStreamState = DashStreamState()
    var fsConfQueue = FullSendConfQueue()
    var fsConfWebs = [String: WKWebView]()
    private var lastServerResyncAt = Date.distantPast, lastLocalResyncAt = Date.distantPast

    private var waitingForFirstFrame = false

    /// The first --trees frame already lists the workspaces. Give it a head start
    /// over the first tick and visit, with a bounded fallback for each missing host.
    private func startDashboardStreams() {
        waitingForFirstFrame = true
        paneReplay.start()
        streamDash()
        if macSide { streamLocalDash() }
        DispatchQueue.main.asyncAfter(deadline: .now() + TreesPolicy.firstFrameWait) { [weak self] in
            guard let self else { return }
            self.waitingForFirstFrame = false
            self.fetchMissingInitialTrees()
        }
    }

    private func fetchMissingInitialTrees(only: TreesSide? = nil) {
        let server = only != .mac && !initialServerTreesDone && treesProc == nil
        let local = only != .server && macSide && !initialLocalTreesDone && localTreesProc == nil
        if server || local { pushTrees(server: server, local: local) }
    }

    private struct UncheckedBox<T>: @unchecked Sendable { let value: T }
    private let streamParseQ = DispatchQueue(label: "greenlight.stream.parse", qos: .userInitiated)
    private var dirtyDashWebs = Set<ObjectIdentifier>(), dirtyTermWebs = Set<ObjectIdentifier>()
    private var lastTreesJSON: ValidatedJSON?
    private var lastTermMetricsSig = "", lastProjectsSig = ""
    private var serverStreamGen: UInt64 = 0, localStreamGen: UInt64 = 0

    private func isWebVisible(_ w: WKWebView) -> Bool {
        guard let win = w.window else { return true }
        return win.isVisible
    }

    private func flushDirtyWebs() {
        if !dirtyDashWebs.isEmpty {
            let liveDash = Set(webs.map(ObjectIdentifier.init))
            dirtyDashWebs.formIntersection(liveDash)
            if !dirtyDashWebs.isEmpty, let payload: ValidatedJSON = dashSnapJSON ?? dashSnapObj.flatMap({ encodeJSONLiteral($0) }) {
                if dashSnapJSON == nil { dashSnapJSON = payload }
                for w in webs {
                    let id = ObjectIdentifier(w)
                    if dirtyDashWebs.contains(id), readyDash.contains(id), isWebVisible(w) {
                        dirtyDashWebs.remove(id)
                        w.callJSRawJSON("window.mc && mc.update", payload)
                    }
                }
            }
        }
        if !dirtyTermWebs.isEmpty {
            let liveTerm = Set(termWebs.map(ObjectIdentifier.init))
            dirtyTermWebs.formIntersection(liveTerm)
            if !dirtyTermWebs.isEmpty, let payload: ValidatedJSON = lastTreesJSON ?? lastTreesObj.flatMap({ encodeJSONLiteral($0) }) {
                if lastTreesJSON == nil { lastTreesJSON = payload }
                for w in termWebs {
                    let id = ObjectIdentifier(w)
                    if dirtyTermWebs.contains(id), isWebVisible(w) {
                        dirtyTermWebs.remove(id)
                        w.callJSRawJSON("window.term && term.workspaces", payload)
                    }
                }
            }
        }
    }

    func streamDash() {
        serverFrameAt = Date()
        serverStreamState.reset()
        serverStreamGen &+= 1
        let gen = serverStreamGen
        dashProc = ssh("\(pyCmd(on: host, env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees", mux: false, keepStdin: true,
                       onLine: { [weak self] l in self?.enqueueDashFrame(l, server: true, gen: gen) },
                       onExit: { [weak self] _ in
            self?.closeStdin(self?.dashProc)
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) { self?.streamDash() }
        })
    }
    /// A stream's poke pipe (keepStdin), closed once it ends rather than whenever its Process is released.
    private func closeStdin(_ p: Process?) { try? (p?.standardInput as? Pipe)?.fileHandleForWriting.close() }

    func ensureLocalDashIfNeeded() {
        guard macSide, localDashProc == nil else { return }
        if !localScanned {
            localScanned = true
            scanThenCleanUpLocal()
        }
        streamLocalDash()
    }

    func streamLocalDash() {
        guard macSide else { return }
        localFrameAt = Date()
        localStreamState.reset()
        localStreamGen &+= 1
        let gen = localStreamGen
        localDashProc = ssh("\(pyCmd(on: "local", env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees", on: "local", mux: false, keepStdin: true,
                            onLine: { [weak self] l in self?.enqueueDashFrame(l, server: false, gen: gen) }, onExit: { [weak self] _ in
            self?.closeStdin(self?.localDashProc)
            self?.localDashProc = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) { self?.ensureLocalDashIfNeeded() }
        })
    }

    private func enqueueDashFrame(_ l: String, server: Bool, gen: UInt64) {
        guard l.hasPrefix("{") else { return }
        streamParseQ.async { [weak self] in
            guard let d = l.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return }
            let box = UncheckedBox(value: obj)
            DispatchQueue.main.async {
                guard let self, gen == (server ? self.serverStreamGen : self.localStreamGen) else { return }
                self.dashFrameParsed(box.value, server: server)
            }
        }
    }

    /// One `dash.py stream --trees` line (full snapshot, compact `heartbeat`, or partial `delta`), from server or local Mac.
    func dashFrame(_ l: String, server: Bool) {
        guard l.hasPrefix("{"), let d = l.data(using: .utf8), let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return }
        dashFrameParsed(obj, server: server)
    }

    private func dashFrameParsed(_ obj: [String: Any], server: Bool) {
        Diag.enter("dashFrame"); defer { Diag.leave() }
        let action = server ? serverStreamState.apply(obj) : localStreamState.apply(obj)
        switch action {
        case let .error(errObj, basement):
            if let b = basement { takeTrees(b, server: server) }
            else if waitingForFirstFrame { fetchMissingInitialTrees(only: server ? .server : .mac) }
            if server && serverSnapObj == nil && localSnapObj == nil {
                for w in webs where readyDash.contains(ObjectIdentifier(w)) { w.callJS("window.mc && mc.update", [errObj]) }
            }
        case let .heartbeat(_, _, paneEvents, fresh):
            noteFrame(server: server, listingFresh: fresh, listedAt: obj["listedAt"])
            acceptSnapshot(nil, server: server)
            deliverPaneEvents(paneEvents, server: server)
        case .resyncNeeded:
            // Sequence gap or missing thumbs cache: gracefully force a full resync without tight restart loops.
            let now = Date()
            if server {
                guard now.timeIntervalSince(lastServerResyncAt) > 5 else { return }
                lastServerResyncAt = now
                serverStreamState.reset()
                serverStreamGen &+= 1
                if let p = dashProc, p.isRunning { p.terminate() } else { pushTrees(server: true, local: false) }
            } else {
                guard now.timeIntervalSince(lastLocalResyncAt) > 5 else { return }
                lastLocalResyncAt = now
                localStreamState.reset()
                localStreamGen &+= 1
                if let p = localDashProc, p.isRunning { p.terminate() } else { pushTrees(server: false, local: true) }
            }
        case let .update(snap, basement, _, basementChanged, fresh, paneEvents):
            noteFrame(server: server, listingFresh: fresh && !basementChanged, listedAt: obj["listedAt"])
            if basementChanged, let basement {
                takeTrees(basement, server: server)
                if server { serverTreesFetched = false } else { localTreesFetched = false }
            } else {
                if waitingForFirstFrame && !fresh { fetchMissingInitialTrees(only: server ? .server : .mac) }
                deliverPaneEvents(paneEvents, server: server)
            }
            acceptSnapshot(snap, server: server)
        }
    }

    private func noteFrame(server: Bool, listingFresh: Bool, listedAt: Any?) {
        let now = Date()
        if server { serverFrameAt = now } else { localFrameAt = now }
        guard listingFresh else { return }
        if server { streamTreesAt = now } else { localStreamTreesAt = now }
        retakeStreamTrees(server: server, listedAt: listedAt)
    }

    private func acceptSnapshot(_ board: [String: Any]?, server: Bool) {
        // Heartbeats and sidebar-only deltas already applied their metadata to the host's snapshot.
        guard let snap = board ?? (server ? serverStreamState.lastSnap : localStreamState.lastSnap) else { return }
        if server { serverSnapObj = snap } else { localSnapObj = snap }
        publishDashSnap(heartbeat: board == nil)
    }

    /// An event can arrive even if listing the worktrees failed. Deliver it without advancing the listing clock.
    private func deliverPaneEvents(_ events: [[String: Any]]?, server: Bool) {
        guard let events, !events.isEmpty else { return }
        var payload = (server ? serverTreesObj : localTreesObj) ?? [:]
        payload["pane_events"] = events
        takeTrees(payload, server: server, refreshClock: false)
    }

    var dashboardWork = DashboardWork()

    var pushedDark = false, pushedTerm = ""  // the first tick pushes both
    var pushedRepos = "", pushedMono = "", pushedBell = "", pushedDecisions = "", pushedChat = "", pushedOrb = "", pushedMotion = 0.6, pushedSlide = 0.25, pushedLocal = localDefault
    /// A regular app now: app, Edit and Window menus. ⌘A/C/V/X/Z in text fields route through Edit.
    func mainMenu() {
        let bar = NSMenu()
        func menu(_ title: String, _ items: [(String, String, String)], target: AnyObject? = nil) -> NSMenu {
            let m = NSMenu(title: title)
            for (t, a, k) in items {
                if t == "-" { m.addItem(.separator()); continue }
                m.addItem(withTitle: t, action: Selector(a), keyEquivalent: k).target = a.hasPrefix("app") ? target : nil
            }
            bar.addItem(withTitle: title, action: nil, keyEquivalent: "").submenu = m
            return m
        }
        _ = menu("Greenlight", [("Settings…", "appSettings", ","), ("-", "", ""),
                                 ("Hide Greenlight", "hide:", "h"), ("Quit Greenlight", "terminate:", "q")], target: self)
        _ = menu("File", [("New Window", "appNewWindow", "n"), ("New Greenlight Center Window", "appNewL1", ""), ("Open Projects…", "appOpenProjects", "N")], target: self)
        _ = menu("Edit", [("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("-", "", ""), ("Cut", "cut:", "x"), ("Copy", "copy:", "c"),
                          ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")])
        let look = NSMenu(title: "Appearance")  // View › Appearance: the same choice as Settings › Appearance (§10.19)
        for (i, (_, t)) in Self.appearances.enumerated() {
            let it = look.addItem(withTitle: t, action: #selector(appAppearanceMenu(_:)), keyEquivalent: ""); it.target = self; it.tag = i
        }
        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Appearance", action: nil, keyEquivalent: "").submenu = look
        let fs = view.addItem(withTitle: "Enter Full Screen", action: #selector(toggleFullScreen(_:)), keyEquivalent: "f")  // in place of AppKit's, which would send a guest's to itself
        fs.keyEquivalentModifierMask = [.control, .command]; fs.target = self
        bar.addItem(withTitle: "View", action: nil, keyEquivalent: "").submenu = view
        NSApp.windowsMenu = menu("Window", [("Minimize", "performMiniaturize:", "m"), ("Zoom", "performZoom:", ""), ("Close", "performClose:", "w"),
                                            ("-", "", ""), ("Show/Hide Chat", "appToggleChat", "C"), ("Live Chat", "appLive", "L"), (micMenuTitle(muted: false), "appMuteMic", "M"),
                                            ("Up to Greenlight Center", "appGoUp", "G"), ("Basement (Terminal)", "appToggleTerm", "T"),
                                            ("Command Palette…", "appJumpTerm", "j"), ("Actions…", "appPaletteActions", "P"),
                                            ("Decision Queue", "appQueue", "U"), ("Reload Dashboard", "appReload", "r")], target: self)
        // the Basement's Back / Forward (issue 294): ⌥⌘[ / ⌥⌘], which the page answers itself; a click here asks the key terminal window
        let win = NSApp.windowsMenu, at = (win?.items.firstIndex { $0.action == #selector(appPaletteActions) } ?? -1) + 1
        for (i, (t, a, k)) in [("Back", #selector(appTermBack), "["), ("Forward", #selector(appTermForward), "]")].enumerated() {
            let it = NSMenuItem(title: t, action: a, keyEquivalent: k)
            it.keyEquivalentModifierMask = [.command, .option]; it.target = self
            win?.insertItem(it, at: at + i)
        }
        _ = menu("Help", [("Report a Bug…", "appReportBug", "")], target: self)
        NSApp.mainMenu = bar
    }
    /// The Greenlight Center window `k` is: the main one (nil L1; a view it gave its own window, or its popped-out chat, too) or another;
    /// nil for any other window.
    func l1Of(_ k: NSWindow?) -> (l: L1?, w: NSWindow)? {
        guard let k else { return nil }
        if k === window || k === chat.window || viewWindows.values.contains(k) { return (nil, k) }  // the main chat, popped out, is its too
        return centerL1(k).map { ($0, $0.w) }  // an L1's popped-out chat: that L1's
    }
    @objc func appNewWindow() { newWindow(in: NSApp.keyWindow) }
    /// ⌘N makes another of the window you're in: in Greenlight Center, another Greenlight Center with its projects; else a terminal window.
    func newWindow(in k: NSWindow?) {
        if let c = l1Of(k) { newL1(c.l.map(\.only) ?? mainOnly, from: c.w); return }  // an L1 on All projects (nil) stays All
        let tid = termWins.first { $0.value === k }?.key
        newTermWindow(tid.map(termOnly) ?? (upstairs ? mainOnly : termOnly(0)), from: tid == nil ? nil : k)  // the projects of the terminal you're in, else the floor that's up
    }
    @objc func appNewL1() { newL1(l1Of(NSApp.keyWindow)?.l.map(\.only) ?? mainOnly, from: NSApp.keyWindow) }  // the projects of the one you're in
    /// ⌘⇧N: Open projects, on New window, in the window you're in. Its pages answer the key themselves; this is for the chat pane, a
    /// title bar or the Window menu. Anywhere else: Greenlight Center's.
    @objc func appOpenProjects() { openProjects(in: NSApp.keyWindow) }
    /// Greenlight Center up and key, for a dialog in it: show() leaves a popped-out chat in front (placeChat), so the main window comes after.
    func frontMain() { show(); if !window.isKeyWindow { presentWindow(window, activate: false) } }  // --uitest: ordered back, as ever
    func openProjects(in k: NSWindow?) {
        if let c = l1Of(k) {
            if let l = c.l, !l.w.isKeyWindow { presentWindow(l.w, activate: false) }  // from its popped-out chat: up comes its window, as the main one's
            else if c.l == nil, c.w !== window, !viewWindows.values.contains(c.w) { frontMain() }  // the popped-out chat: its dialog is the main window's, so up it comes
            l1Pick(here: false, in: c.l, on: c.w.contentView as? WKWebView); return
        }
        if let k, termWins.values.contains(k) { (k.contentView as? WKWebView)?.callJS("window.newWindowIfFree"); return }  // not over its dialog, palette or a rename
        frontMain(); l1Pick(here: false)  // Settings, the inbox…: Greenlight Center's, in front
    }
    @objc func appSettings() { greenlight.settingsOpen = true; greenlight.inboxOpen = false }

    /// First launch on the native engine (#195): another ADE on the host and no repos yet opens Settings → Import, once.
    var importProbe: RulesStore?
    func offerImport() {
        guard !ud.bool(forKey: "importOffered") else { return }
        let rs = RulesStore(); importProbe = rs
        rs.call("import-detect", "-", onError: { [weak self] in self?.importProbe = nil }) { [weak self] j in
            guard let self else { return }
            self.importProbe = nil
            let found = (j["sources"] as? [String: Bool]) ?? [:]
            guard j["native"] as? Bool == true else { return }  // Orca's own users: nothing to import into yet
            ud.set(true, forKey: "importOffered")
            guard (j["repos"] as? Int ?? 0) == 0, RulesStore.importSources.contains(where: { found[$0.0] == true }) else { return }
            self.greenlight.settingsTab = "Import"; self.appSettings()
        }
    }
    @objc func appReload() { loadFluid(l1s.values.first { $0.w.isKeyWindow }?.web) }

    /// Help › Report a Bug…: a title and description, then the full issue diag.py would file (its trail, re-checked for
    /// leaks on greenlight's host), then Save… or File on GitHub. Nothing leaves this Mac before that last click.
    @objc func appReportBug() {
        let a = NSAlert()
        a.messageText = "Report a Bug"
        a.informativeText = "The report goes on GitHub, in public. Greenlight adds its diagnostic trail: event kinds, timings and error classes, with names hashed and no messages. You'll see all of it before anything is sent. Leave names, paths and secrets out of what you write."
        let box = NSView(frame: NSRect(x: 0, y: 0, width: 420, height: 176))
        let t = NSTextField(frame: NSRect(x: 0, y: 150, width: 420, height: 24))
        t.placeholderString = "What went wrong, in a line"
        let sv = NSTextView.scrollableTextView()
        sv.frame = NSRect(x: 0, y: 0, width: 420, height: 142)
        sv.borderType = .bezelBorder
        let tv = sv.documentView as! NSTextView
        tv.isRichText = false; tv.font = .systemFont(ofSize: DS.TypeRole.label.size); tv.isAutomaticQuoteSubstitutionEnabled = false
        box.addSubview(t); box.addSubview(sv)
        a.accessoryView = box
        a.addButton(withTitle: "Preview…"); a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = t
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        bugReport(t.stringValue, tv.string, execute: false)
    }
    /// diag.py report on greenlight's host, with this app's own events on stdin (it checks them like its own).
    func bugReport(_ title: String, _ body: String, execute: Bool, shown: String? = nil) {
        Diag.q.async { [weak self] in
            let app = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n").suffix(500)
                .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) }
            let input = (try? JSONSerialization.data(withJSONObject: ["title": title, "body": body, "app_events": app, "shown": shown.map { $0 as Any } ?? NSNull()])) ?? Data("{}".utf8)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                var out = ""
                _ = ssh("\(py)/diag.py report --json\(execute ? " --execute" : "")", stdin: String(decoding: input, as: UTF8.self),
                        onLine: { out += $0 }, onExit: { [weak self] code in
                    let j = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any] ?? [:]
                    self?.bugResult(j, code, title, body, execute)
                })
            }
        }
    }
    func bugResult(_ j: [String: Any], _ code: Int32, _ title: String, _ body: String, _ executed: Bool) {
        let a = NSAlert()
        NSApp.activate(ignoringOtherApps: true)
        guard j["ok"] as? Bool == true else {
            a.messageText = j["blocked"] != nil ? "Not sent" : "Couldn't make the report"
            a.informativeText = j["reason"] as? String ?? "diag.py on \(host.isEmpty ? "this Mac" : host) didn't answer (exit \(code)). Is greenlight synced there?"
            a.runModal(); return
        }
        if executed {
            a.messageText = j["filed"] as? Bool == true ? "Filed" : "Finish on GitHub"
            a.informativeText = j["filed"] as? Bool == true ? "Thank you. The issue is open in your browser." :
                "gh isn't set up where greenlight runs, so GitHub's form is open with your title and description. Attach the bundle you saved."
            if let u = (j["url"] as? String).flatMap(URL.init(string:)), ["http", "https"].contains(u.scheme?.lowercased() ?? "") { NSWorkspace.shared.open(u) }
            a.runModal(); return
        }
        a.messageText = "This is the whole report"
        a.informativeText = "It will be public on github.com/\(j["repo"] as? String ?? "cbarraford/greenlight"). Events that failed the privacy check are already left out."
        let sv = NSTextView.scrollableTextView()
        sv.frame = NSRect(x: 0, y: 0, width: 560, height: 320)
        let tv = sv.documentView as! NSTextView
        tv.isEditable = false; tv.font = .monospacedSystemFont(ofSize: DS.TypeRole.caption.size, weight: .regular)
        tv.string = "\(j["title"] as? String ?? "")\n\n\(j["body"] as? String ?? "")"
        a.accessoryView = sv
        a.addButton(withTitle: "File on GitHub"); a.addButton(withTitle: "Save Bundle…"); a.addButton(withTitle: "Cancel")
        switch a.runModal() {
        case .alertFirstButtonReturn: bugReport(title, body, execute: true, shown: j["body"] as? String)  // what was shown, not a rebuild
        case .alertSecondButtonReturn:
            let s = NSSavePanel()
            s.nameFieldStringValue = "greenlight-bug-report.json"
            if s.runModal() == .OK, let u = s.url, let d = j["data"],
               let data = try? JSONSerialization.data(withJSONObject: d, options: [.prettyPrinted, .sortedKeys]) { try? data.write(to: u) }
        default: break
        }
    }
    @objc func appToggleTerm() { toggleTerm(in: keyCenterWindow) }
    /// ⌘⇧T in window `k`: a second Center, its popped-out chat or its Basement switches that Center's floors (issue 450); anywhere
    /// else, the main window's.
    func toggleTerm(in k: NSWindow?) {
        if let l = l1(of: k) { return l1Down(l, to: nil) }
        if let l = basementOwner(termWins.first { $0.value === k }?.key) { return l1Up(l) }
        if let l = centerL1(k) { return l.down ? l1Up(l) : l1Down(l, to: nil) }  // its popped-out chat: its floors as it left them
        toggleTerm()
    }
    let paletteModel = PaletteModel()
    var palettePanel: PalettePanel?
    weak var paletteReturnWindow: NSWindow?
    weak var paletteTermWeb: WKWebView?
    private var transcriptSearchWork: DispatchWorkItem?
    private var transcriptSearchProcs: [Process] = []
    private var transcriptSearchGen: Int = 0
    private var transcriptIndexLastKick: Date = .distantPast
    private var paletteSelectedProjects: [String]? = nil
    private var paletteSavedProjects: [[String: Any]] = []
    private var paletteConfiguredProjects: [[String: Any]] = []

    private func ensurePalettePanel() -> PalettePanel {
        if let p = palettePanel { return p }
        let p = PalettePanel()
        let hostView = NSHostingView(rootView: CommandPaletteView(model: paletteModel, look: greenlight.chromeLook))
        hostView.sizingOptions = []
        p.contentView = hostView
        p.onDismiss = { [weak self] in self?.closePalette(restoreFocus: false) }
        paletteModel.onClose = { [weak self] in self?.closePalette(restoreFocus: true) }
        paletteModel.onExecute = { [weak self] target in self?.executePaletteAction(target) }
        paletteModel.onTranscriptSearch = { [weak self] query, scope in self?.scheduleTranscriptSearch(query: query, scope: scope) }
        palettePanel = p
        return p
    }

    /// ⌘J from any floor: unified cross-floor Command Palette (DESIGN.md §10.15).
    @objc func appJumpTerm() { togglePalette(actionsMode: false) }
    /// Window › Back / Forward through the terminals shown in the key Basement window. The page answers ⌥⌘[ / ⌥⌘] itself (by the
    /// physical [ and ] keys) while it has the keys; one of those that comes here from it is one it turned down (a dialog, a goal
    /// being typed), so it stays down. A click, Return in the menu, another layout's [, or the keys while a title-bar control has
    /// them run it, and the page still checks it's free.
    @objc func appTermBack() { termHistory("term.back") }
    @objc func appTermForward() { termHistory("term.forward") }
    func termHistory(_ fn: String) {
        guard let web = keyTermWindow?.contentView as? WKWebView else { return }
        if let e = NSApp.currentEvent, e.type == .keyDown, [kVK_ANSI_LeftBracket, kVK_ANSI_RightBracket].contains(Int(e.keyCode)),
           web.window?.firstResponder === web { return }
        web.callJS(fn)
    }
    /// --uitest: the window a menu click is in (the app is never active there, so it has no key window)
    weak var uitestKeyWindow: NSWindow?
    /// The Basement window the menus act on: the key window, if it's a terminal window
    var keyTermWindow: NSWindow? { (uitestKeyWindow ?? NSApp.keyWindow).flatMap { termWins.values.contains($0) ? $0 : nil } }
    /// ⌘⇧P from any floor: Command Palette directly in `>` Actions mode.
    @objc func appPaletteActions() { togglePalette(actionsMode: true) }

    func togglePalette(actionsMode: Bool) {
        if let p = palettePanel, p.isVisible {
            if actionsMode && !paletteModel.actionsMode {
                paletteModel.actionsMode = true
            } else {
                closePalette(restoreFocus: true)
            }
            return
        }
        openPalette(actionsMode: actionsMode, from: uitestKeyWindow ?? NSApp.keyWindow)
    }

    func openPalette(actionsMode: Bool, from hostWin: NSWindow?) {
        let anchorWin = (hostWin === palettePanel ? paletteReturnWindow : hostWin) ?? NSApp.keyWindow
        paletteReturnWindow = anchorWin
        let activeTermId = anchorWin.flatMap { w in termWins.first { $0.value === w }?.key }
        let anchorL1 = centerL1(anchorWin)  // a second Center or its popped-out chat: its own Basement's tabs (none before its first trip down), as its actions run there
        let termWeb: WKWebView? = (activeTermId ?? anchorL1?.tid).flatMap { termWins[$0]?.contentView as? WKWebView }
            ?? (anchorL1 == nil && termLoaded ? termWins[0]?.contentView as? WKWebView : nil)
        paletteTermWeb = termWeb
        let currentFloor: String = activeTermId.map { floors[$0]?.at ?? "basement" } ?? "center"

        let hostsList = sshHosts()
        let projectsList = effectiveProjList()
        let configuredList = savedProjects
        let rawOnly = windowPick(anchorWin)
        let activeOnly: [String]? = projectsLoaded ? live(rawOnly) : rawOnly
        paletteSelectedProjects = activeOnly
        paletteSavedProjects = projectsList
        paletteConfiguredProjects = configuredList
        let forwardedList = Array(tunnels.keys)
        let build: ([String: Any]?) -> [PaletteItem] = { [weak self] termSnap in
            guard let self else { return [] }
            return PaletteBuilder.buildItems(
                pucks: self.greenlight.pucks,
                treesObj: self.lastTreesObj,
                termSnap: termSnap,
                sshHosts: hostsList,
                primaryHost: host,
                localHostLabel: self.greenlight.localShown,
                savedProjects: projectsList,
                forwardedPorts: forwardedList,
                currentFloor: currentFloor,
                settingsMac: SettingsView.mac,
                settingsGl: SettingsView.gl,
                liveHostMetrics: self.greenlight.hostMetrics,
                selectedProjects: activeOnly,
                configuredProjects: configuredList
            )
        }

        let panel = ensurePalettePanel()
        cancelTranscriptSearch()
        panel.appearance = appAppearance
        let screenFrame = (anchorWin?.screen ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1280, height: 800)
        let geom = paletteFrame(host: anchorWin?.frame, screen: screenFrame)
        paletteModel.reset(items: build(nil), actionsMode: actionsMode, showPreview: geom.withPreview)
        panel.setFrame(geom.frame, display: true)
        panel.makeKeyAndOrderFront(nil)
        Diag.event("action", ["cmd": "palette"])

        if let web = termWeb {
            web.callJS("window.term && term.paletteSnapshot", []) { [weak self] res, _ in
                guard let self, let snap = res as? [String: Any], self.palettePanel?.isVisible == true else { return }
                self.paletteModel.allItems = build(snap)
            }
        }
    }

    private func cancelTranscriptSearch() {
        transcriptSearchWork?.cancel()
        transcriptSearchWork = nil
        transcriptSearchGen &+= 1
        let procs = transcriptSearchProcs
        transcriptSearchProcs.removeAll()
        for p in procs where p.isRunning { p.terminate() }
    }

    private func scheduleTranscriptSearch(query: String, scope: PaletteScope) {
        cancelTranscriptSearch()
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !paletteModel.actionsMode, scope == .transcript || (scope == .all && trimmed.count >= 2) else {
            paletteModel.transcriptSearching = false
            paletteModel.transcriptPending = 0
            return
        }
        let gen = transcriptSearchGen
        paletteModel.transcriptSearching = true
        let delay: TimeInterval = (scope == .transcript && trimmed.isEmpty) ? 0.0 : 0.12
        let work = DispatchWorkItem { [weak self] in
            self?.runTranscriptSearch(query: trimmed, gen: gen)
        }
        transcriptSearchWork = work
        if delay == 0 {
            work.perform()
        } else {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
        }
    }

    private func runTranscriptSearch(query: String, gen: Int) {
        guard gen == transcriptSearchGen else { return }
        guard palettePanel?.isVisible == true else {
            paletteModel.transcriptSearching = false
            return
        }
        let targetHosts: [String] = isLocalHost(host) ? ["local"] : [host, "local"]
        var remaining = targetHosts.count
        var mergedHits: [PaletteTranscriptHit] = []
        var totalPending = 0
        var pendingHosts: [String] = []

        for h in targetHosts {
            var out = ""
            let cmd = query.isEmpty
                ? "\(pyCmd(on: h))/transcript_search.py recent --limit 25 --budget 0.4 --sync-ttl 5"
                : "\(pyCmd(on: h))/transcript_search.py search --stdin --limit 25 --budget 0.4 --sync-ttl 5"
            let proc = ssh(cmd, on: h, stdin: query, onLine: { out += $0 }, onExit: { [weak self] _ in
                guard let self, gen == self.transcriptSearchGen else { return }
                if let data = out.data(using: .utf8),
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    let parsed = PaletteBuilder.parseTranscriptHits(obj, host: h)
                    mergedHits.append(contentsOf: parsed.hits)
                    if parsed.pending > 0 {
                        totalPending += parsed.pending
                        pendingHosts.append(h)
                    }
                }
                remaining -= 1
                if remaining == 0 {
                    self.transcriptSearchProcs.removeAll()
                }
                guard self.palettePanel?.isVisible == true else {
                    self.paletteModel.transcriptSearching = false
                    return
                }
                // Publish progressively as each host completes so a slow/offline remote host never blocks local hits.
                let sortedHits = mergedHits.sorted { a, b in
                    if query.isEmpty { return a.tsMs > b.tsMs }
                    if a.score != b.score { return a.score > b.score }
                    return a.tsMs > b.tsMs
                }
                self.paletteModel.transcriptItems = PaletteBuilder.buildTranscriptItems(
                    hits: sortedHits,
                    pucks: self.greenlight.pucks,
                    treesObj: self.lastTreesObj,
                    primaryHost: host,
                    localHostLabel: self.greenlight.localShown,
                    selectedProjects: self.paletteSelectedProjects,
                    savedProjects: self.paletteSavedProjects,
                    configuredProjects: self.paletteConfiguredProjects
                )
                self.paletteModel.transcriptPending = totalPending
                self.paletteModel.transcriptSearching = remaining > 0
                if remaining == 0, totalPending > 0, Date().timeIntervalSince(self.transcriptIndexLastKick) > 60 {
                    self.transcriptIndexLastKick = Date()
                    for ph in pendingHosts {
                        ssh("\(pyCmd(on: ph))/transcript_search.py index --budget 8 >/dev/null 2>&1", on: ph)
                    }
                }
            })
            transcriptSearchProcs.append(proc)
        }
    }

    func closePalette(restoreFocus: Bool) {
        cancelTranscriptSearch()
        paletteModel.transcriptSearching = false
        guard let p = palettePanel, p.isVisible else { return }
        p.orderOut(nil)
        // Background UI tests route keys by window. A late makeKey after Escape can
        // dismiss the next palette when the test immediately opens it over another window.
        if restoreFocus, !uitest || NSApp.isActive, let ret = paletteReturnWindow, ret.isVisible {
            ret.makeKey()
        }
    }

    /// A palette action in a terminal page. A page not restored yet (a Basement window that never loaded, or still loading) gets it
    /// right after its restore (the `ready` handler), not never: `termLoaded` said only that some terminal page had loaded once.
    private func paletteRun(_ web: WKWebView?, _ args: [Any]) {
        guard let web, let wid = termId(web) else { return }
        if let win = web.window, win !== termWindow, win.isVisible { presentWindow(win) }
        else if let l = basementOwner(wid) { l1Down(l, to: nil, follow: false) } else { down(from: paletteCenter) }
        let at = Date()  // the hold runs from the pick, not from a stalled page's late answer
        web.callJS("(...a) => window.term?.isRestored?.() ? (term.runPaletteAction(...a), 1) : 0", args) { [weak self, weak web] r, err in
            let threw = (err as? WKError)?.code == .javaScriptExceptionOccurred
            guard r as? Int == 0 || (r == nil && err != nil && !threw), let self, let web, termId(web) == wid else { return }  // ran, or threw mid-run: never again; navigation-abort errors still queue
            pendingPalette[wid, default: []].append((at, args)); flushPalette(web)  // restored since it answered: run now; else its ready does
        }
    }
    var pendingPalette: [Int: [(at: Date, args: [Any])]] = [:]
    static let paletteHoldSecs: TimeInterval = 10  // a page that takes longer to restore (hung, reloading) drops the action: never a jump or a Fix CI minutes on
    func flushPalette(_ web: WKWebView?) {
        guard let web, let wid = termId(web), pendingPalette[wid] != nil else { return }
        web.callJS("() => window.term?.isRestored?.() ? 1 : 0") { [weak self, weak web] r, _ in
            guard r as? Int == 1, let self, let web, termId(web) == wid, let q = pendingPalette.removeValue(forKey: wid) else { return }
            q.filter { Date().timeIntervalSince($0.at) < App.paletteHoldSecs }.forEach { web.callJS("window.term && term.runPaletteAction", $0.args) }
        }
    }
    /// The palette's jump to a workspace: in the New window it was opened from (that window's tabs), else the main Basement.
    private func toWorkspaceHere(_ path: String, resume: [String: String] = [:]) {
        guard let web = paletteTermWeb, let win = web.window, win !== termWindow, win.isVisible else { return toWorkspace(path, resume: resume, from: paletteCenter) }
        var payload: [String: Any] = ["ws": path, "app": true]
        if !resume.isEmpty { payload["resume"] = resume }
        paletteRun(web, ["openWs", payload])
    }
    /// The second Greenlight Center window the palette opened over, if it did: a jump down from it comes back up to it.
    private var paletteL1: NSWindow? { centerL1(paletteReturnWindow)?.w }  // over its popped-out chat too
    /// The Greenlight Center the palette opened over (the main one or a second), if it did: a way down leaves that one.
    private var paletteCenter: NSWindow? { paletteReturnWindow === window ? window : paletteL1 }
    private func paletteTargetTermWeb() -> WKWebView? {
        if let l = l1(of: paletteL1) { return l1Basement(l, floor: nil).w.contentView as? WKWebView }  // over a second Center: its own, as its list
        if let w = paletteTermWeb, w.window?.isVisible == true { return w }
        return termWindow.contentView as? WKWebView
    }

    func runPaletteDWIM(_ text: String, from web: WKWebView?) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty, t.count <= 300 else { return }
        let c = greenlight
        let onToast: (DwimToast?) -> Void = { [weak web] toastItem in
            guard let toastItem else { return }
            let msg = toastItem.pending ? "\(toastItem.text) in \(Int(Core.launchGrace)) s" : toastItem.text
            let act = toastItem.undoable ? (toastItem.pending ? "Cancel" : "Undo") : ""
            web?.callJS("window.term && term.dwimToast", [msg, act, toastItem.id.uuidString])
        }
        let ask: (String) -> Void = { [weak self, weak web] note in
            c.send(note + t, shown: t)
            self?.setChat(hidden: false)
            if let web { self?.toastTerm(web, "Asked \(c.name): the answer is in the chat") }
        }
        if dwimCandidate(t) { c.dwim(t, source: "jump", onToast: onToast, otherwise: ask) } else { ask("") }
    }

    func executePaletteAction(_ target: PaletteActionTarget) {
        switch target {
        case let .showTab(key, split):
            paletteRun(paletteTargetTermWeb(), [split ? "showTabSplit" : "showTab", key])
        case let .openWorkspace(path, newSet, split):
            if !newSet && !split {
                toWorkspaceHere(path)
            } else {
                paletteRun(paletteTargetTermWeb(), [newSet ? "openWsNewSet" : "openWsSplit", path])
            }
        case let .resumeSession(path, harness, sessionId, bin, home, runHost):
            var raw: [String: Any] = ["harness": harness, "sessionId": sessionId]
            if let bin { raw["bin"] = bin }
            if let home { raw["home"] = home }
            let normHost = isLocalHost(runHost) ? "local" : runHost
            var clean = resumeOf(raw)
            if clean["harness"] != nil && clean["sessionId"] != nil {
                if wsHostByPath[path] == nil { cachedWsHostByPath[path] = normHost }
                clean["_runHost"] = normHost
            } else {
                clean = [:]
            }
            toWorkspaceHere(path, resume: clean)
        case let .copyText(text, label):
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            if let web = paletteTermWeb { toastTerm(web, "Copied \(label)") }
        case let .openCenterPage(name):
            fluid.callJS("window.mc && mc.openPage", [name])
            show()
        case let .openHost(hostKey, newSet, split):
            if !newSet && !split {
                toWorkspaceHere(hostKey)
            } else {
                paletteRun(paletteTargetTermWeb(), [newSet ? "openWsNewSet" : "openWsSplit", hostKey])
            }
        case let .switchProject(id, _):
            setPick(id.map { [$0] }, window: paletteReturnWindow)  // the window the palette opened over, no other
        case let .openPort(h, port):
            guard let u = URL(string: "http://localhost:\(port)") else { return }
            let key = "\(h):\(port)"
            if isLocalHost(h) || tunnels[key]?.isRunning == true {
                NSWorkspace.shared.open(u)
            } else {
                termMessage(["cmd": "port", "port": port, "ws": "@\(h)"], from: termWins[0]?.contentView as? WKWebView)
            }
        case let .closePort(h, port):
            let key = "\(h):\(port)"
            if let p = tunnels.removeValue(forKey: key) { p.terminate() }
            tunnelState(key, "closed")
        case let .openSetting(tab):
            greenlight.settingsTab = tab
            appSettings()
        case let .termAction(id, arg):
            paletteRun(paletteTargetTermWeb(), arg.map { [id, $0] } ?? [id])
        case let .appAction(id):
            switch id {
            case "goCenter":  // up to the second Center it opened over (one that's up stays); else up from that Basement
                if let l = l1Owning(paletteReturnWindow) { l1Up(l) } else { goUp(from: paletteTermWeb) }
            case "goBasement":  // over a visible Center: its own floor bar's way down (opens the sidebar if on the Pipe, rides on main, a second's to its own)
                if let c = paletteCenter, c.isVisible, let go = floorGo[ObjectIdentifier(c)]?.1 { go("basement") }
                else if let l = l1Owning(paletteReturnWindow) ?? basementOwner(termId(paletteTermWeb)) { l1Down(l, follow: false) }  // its Basement's sidebar, or down from its chat
                else { floorDown("basement"); down(from: nil) }
            case "toggleChat": toggleChat(in: centerL1(paletteReturnWindow), active: NSApp.isActive)  // the chat of the Center it opened over
            case "toggleLive": live(in: paletteReturnWindow)
            case "inbox": greenlight.settingsOpen = false; show(); greenlight.inboxOpen = true
            case "dashOverview": show(); fluid.callJS("window.mc && mc.paletteAction", ["view", "overview"])
            case "dashList": show(); fluid.callJS("window.mc && mc.paletteAction", ["view", "list"])
            case "rescan": rescan()
            case "reloadDash": appReload()
            case "openProjects": openProjects(in: paletteReturnWindow)
            case "newWindow": newWindow(in: paletteReturnWindow)
            case "newL1": appNewL1()
            case "settings": appSettings()
            case "appearanceAuto": greenlight.restyle { ud.set("auto", forKey: "appearance") }; tick()
            case "appearanceLight": greenlight.restyle { ud.set("light", forKey: "appearance") }; tick()
            case "appearanceDark": greenlight.restyle { ud.set("dark", forKey: "appearance") }; tick()
            case "reportBug": appReportBug()
            default: break
            }
        case let .openURL(url):
            if let u = URL(string: url), ["http", "https"].contains(u.scheme?.lowercased() ?? "") {
                NSWorkspace.shared.open(u)
            }
        case let .fixCI(wsPath, _, prompt):
            paletteRun(paletteTargetTermWeb(), ["fixCI", ["ws": wsPath, "prompt": prompt]])
        case let .dwim(text):
            runPaletteDWIM(text, from: paletteTermWeb)
        }
    }
    var lastToggle = Date.distantPast
    /// The voice mode that's on, whichever Center window's chat it's in (one at a time: Voice.start); none: the main chat's.
    var liveVoice: Voice { Voice.live ?? greenlight.voice }
    @objc func appLive() { live(in: keyCenterWindow) }  // ⇧⌘L: live chat on (showing the chat first) or off
    /// Voice mode off wherever it's on; else on in the chat of the Center `k` is (a second one's, or the main one's).
    func live(in k: NSWindow?) {
        let v = liveVoice
        if v.on || v.starting { return v.toggle() }
        let l = centerL1(k)
        if let l { setChat(l, hidden: false) } else { setChat(hidden: false) }
        NSApp.activate(ignoringOtherApps: true)
        (l?.c.voice ?? greenlight.voice).toggle()
    }
    @objc func appMuteMic() {  // ⇧⌘M: voice mode's mic, muted or not. Shows the chat, whose mic knob and status say which
        let v = liveVoice
        guard v.on else { return }
        if let l = l1s.values.first(where: { $0.c.voice === v }) { if !l.chatShown { setChat(l, hidden: false) } } else if !chatShown { setChat(hidden: false) }
        v.toggleMic()
    }
    /// The appearance choices: (stored value, menu and picker title).
    static let appearances = [("auto", "System"), ("light", "Light"), ("dark", "Dark")]
    @objc func appAppearanceMenu(_ item: NSMenuItem) {
        guard Self.appearances.indices.contains(item.tag) else { return }
        greenlight.restyle { ud.set(Self.appearances[item.tag].0, forKey: "appearance") }; tick()
    }
    /// Validates app menu items (full screen, appearance checkmarks, and voice-mode mic mute).
    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        if item.action == #selector(toggleFullScreen(_:)) {
            let w = fsShare.map { NSApp.keyWindow === $0.guest ? $0.host : NSApp.keyWindow } ?? NSApp.keyWindow
            item.title = w?.styleMask.contains(.fullScreen) == true ? "Exit Full Screen" : "Enter Full Screen"
            return w.map { $0.styleMask.contains(.resizable) && !$0.collectionBehavior.contains(.fullScreenAuxiliary) || $0.styleMask.contains(.fullScreen) } ?? false
        }
        if item.action == #selector(appTermBack) || item.action == #selector(appTermForward) { return keyTermWindow != nil }
        if item.action == #selector(appAppearanceMenu(_:)) { item.state = Self.appearances.indices.contains(item.tag) && Self.appearances[item.tag].0 == appearanceMode ? .on : .off; return true }
        guard item.action == #selector(appMuteMic) else { return true }
        item.title = micMenuTitle(muted: liveVoice.micMuted)
        return liveVoice.on
    }
    @objc func appToggleChat() { toggleChat(in: centerL1(keyCenterWindow), active: NSApp.isActive) }  // the chat of the Center you're in
    /// The window a menu key acts in: the key one (--uitest's menuItem: the one it names), or the one the palette opened over while
    /// the palette has the keys.
    var keyCenterWindow: NSWindow? { (uitestKeyWindow ?? NSApp.keyWindow).flatMap { $0 === palettePanel ? paletteReturnWindow : $0 } }
    /// The second Greenlight Center window `k` is, or whose chat `k` is (popped out); nil for any other window.
    func centerL1(_ k: NSWindow?) -> L1? { k.flatMap { k in l1s.values.first { $0.w === k || $0.chatWin === k } } }
    /// l: an L1's chat; nil: the main one's. active: the app's in front (a click on a page's toggle is in it), else a shown chat stays.
    func toggleChat(in l: L1?, active: Bool = true) {  // the menu and the page can both catch one ⌘⇧C: count it once
        if Date().timeIntervalSince(lastToggle) < 0.3 { return }
        lastToggle = Date()
        let hide = (l?.chatShown ?? chatShown) && active
        if let l { setChat(l, hidden: hide) } else { setChat(hidden: hide) }
        if !hide { NSApp.activate(ignoringOtherApps: true) }
    }

    // MARK: the chat: the main window's right pane, or its own window (⧉ in its header; closing that window docks it back)

    var chatHidden = ud.bool(forKey: "chatPaneHidden") { didSet { ud.set(chatHidden, forKey: "chatPaneHidden") } }  // new key: the pane starts open
    let split = Split()
    /// ponytail: NSSplitView leaves its old divider drawn over the web view after a move; draw none, the pane draws its own edge.
    class Split: NSSplitView { override var dividerColor: NSColor { .clear } }
    lazy var chatSlot: NSView = { let v = App.chatPane(); v.isHidden = chatHidden || greenlight.chatOut; return v }()
    /// A Greenlight Center window's chat pane (the main one's and each L1's): the chat goes in under its 1px left edge.
    static func chatPane() -> NSView {
        let v = NSView(), edge = NSBox()
        edge.boxType = .custom; edge.titlePosition = .noTitle; edge.borderWidth = 0; edge.fillColor = dsDynamic(DS.Palette.borderSubtle); edge.translatesAutoresizingMaskIntoConstraints = false  // §10.1: one hairline, border.subtle, following the appearance
        v.addSubview(edge, positioned: .above, relativeTo: nil)
        NSLayoutConstraint.activate([edge.leadingAnchor.constraint(equalTo: v.leadingAnchor), edge.widthAnchor.constraint(equalToConstant: 1),
                                     edge.topAnchor.constraint(equalTo: v.topAnchor), edge.bottomAnchor.constraint(equalTo: v.bottomAnchor)])
        return v
    }
    /// The chat into `home` (its pane, under the edge, or its own window), filling it.
    static func dock(_ chat: NSView, in home: NSView) {
        chat.removeFromSuperview()
        chat.translatesAutoresizingMaskIntoConstraints = false
        home.addSubview(chat, positioned: .below, relativeTo: nil)  // under the pane's edge
        NSLayoutConstraint.activate([chat.leadingAnchor.constraint(equalTo: home.leadingAnchor), chat.trailingAnchor.constraint(equalTo: home.trailingAnchor),
                                     chat.topAnchor.constraint(equalTo: home.topAnchor), chat.bottomAnchor.constraint(equalTo: home.bottomAnchor)])
    }
    var chatShown: Bool { greenlight.chatOut ? chatWindowLoaded && chatWindow.isVisible : window.isVisible && !chatSlot.isHidden }

    func setChat(hidden: Bool) {
        if !greenlight.prompting { greenlight.hint = "" }  // a hovered control going away sends no hover-exit
        chatHidden = hidden
        if !hidden { greenlight.inboxOpen = false }  // asking for the chat closes the inbox
        placeChat()
    }
    func popChat(out: Bool) {
        if !greenlight.prompting { greenlight.hint = "" }  // the pop knob moves out from under the cursor: no hover-exit comes
        greenlight.chatOut = out
        if !out && chatWindowLoaded { chatWindow.orderOut(nil) }
        chatHidden = false
        placeChat()
        if !out { window.makeKeyAndOrderFront(nil) }  // back on the right wall: show it there
    }

    /// Puts the chat view where it belongs: the pane, or its window; hidden if `chatHidden`.
    func placeChat(present: Bool = true) {
        let home = greenlight.chatOut ? chatWindow.contentView! : chatSlot
        if chat.superview !== home { App.dock(chat, in: home) }
        let pane = !greenlight.chatOut && !chatHidden
        window.minSize = centerMinSize; termWins[0]?.minSize = centerMinSize  // one size for every floor: the Basement's can't go below Center's
        if pane { App.widen(window, to: App.paneMinWidth, display: window.isVisible); termWins[0].map { App.widen($0, to: App.paneMinWidth, display: $0.isVisible) } }
        if chatSlot.isHidden == pane {
            chatSlot.isHidden = !pane
            split.adjustSubviews(); split.layoutSubtreeIfNeeded()
            if termOrb.isVisible { placeOrb(termOrb) }
        }
        if pane && chatSlot.frame.width < 320 { App.defaultDivider(split) }  // a restored collapse comes back a sliver
        if greenlight.chatOut && !chatHidden { if present { chatWindow.makeKeyAndOrderFront(nil) } } else if greenlight.chatOut { chatWindow.orderOut(nil) }
        if !chatHidden { greenlight.missed = 0 }
        tick()  // the dashboard's chat toggle
        scheduleSessionSave()
    }

    var chatWindowLoaded = false
    lazy var chatWindow: NSWindow = { let w = makeChatWindow(greenlight.name, frame: "chat"); chatWindowLoaded = true; return w }()
    /// A chat's own window (its pop-out knob): the main chat's, or an L1's; closing it docks the chat back.
    func makeChatWindow(_ title: String, frame name: String) -> NSWindow {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 440, height: 680), styleMask: [.titled, .closable, .miniaturizable, .resizable],
                         backing: .buffered, defer: false)
        w.title = title
        w.titlebarAppearsTransparent = true
        w.backgroundColor = dsDynamic(DS.Palette.bgSurface)  // the chat pane's own surface
        w.isReleasedWhenClosed = false
        w.minSize = NSSize(width: 340, height: 360)
        w.contentView = NSView()
        w.delegate = self
        if uitest || !w.setFrameUsingName(name) { w.center() }
        if !uitest { w.setFrameAutosaveName(name) }
        return w
    }

    // the dashboard keeps 480pt, the chat pane 320pt
    func splitView(_ v: NSSplitView, constrainMinCoordinate p: CGFloat, ofSubviewAt i: Int) -> CGFloat { max(p, 480) }
    func splitView(_ v: NSSplitView, constrainMaxCoordinate p: CGFloat, ofSubviewAt i: Int) -> CGFloat { min(p, v.bounds.width - 320) }

    // MARK: L1's projects: the Open projects dialog B1/B2 have (in the dashboard page), built at launch from projects.json + dash.py trees

    let l1Floor = FloorState()
    var projList = [[String: Any]]()  // id ("" No Man's Land), name, color, repos, paths (its worktrees), busy
    var projectsLoaded = false  // true once dash.py trees (or a terminal page with trees) has listed the projects
    var lastTreesObj: [String: Any]?  // newest valid dash.py trees payload, replayed to terminal pages and recomputed on project/theme changes
    var paneReplay = PaneReplay()  // the current refresh's pane states, every host's, for a page that loads (each publish carries only its own)
    var readyDash = Set<ObjectIdentifier>(), waitingDash = Set<ObjectIdentifier>()  // dashboard webviews that have received mc.paths vs ones waiting on projectsLoaded
    /// The main Greenlight Center's own pick, apart from its Basement's (termOnly0); nil: all projects. Saved as an array ([]: all) so
    /// launch can tell a key never written (seeded once from termOnly0) from All.
    var mainOnly: [String]? { livePick(ud.array(forKey: "centerOnly") as? [String], known: nil) }
    /// A Greenlight Center window's pick (l: an L1; nil: the main one), changed: that window and its Chief, never another window.
    func setPick(_ only: [String]?, in l: L1? = nil) {
        let old = livePick(l.map(\.only) ?? mainOnly, known: nil), only = livePick(only, known: nil)  // none ticked is all: never stored empty
        if let l { l.only = only; saveL1s() } else { ud.set(only ?? [], forKey: "centerOnly") }
        syncL1(); syncDashPaths()
        invalidateScopedSurfaces()
        guard only != old else { return }
        let list = effectiveProjList()
        let target = resolveProjectHost(only: live(only) ?? only, projList: list, savedProjects: savedProjects, repoHosts: repoHosts)
        (l?.c ?? greenlight).switchProject(to: target, label: projectChip(only: only, projList: list, projectsLoaded: true).text)
        ensureLocalDashIfNeeded()
    }
    private enum PickTarget { case center(L1?), terminal(Int) }
    /// Which window's project pick `k` acts on: a terminal window's, an L1's or the main Center's (its views, its docked chat).
    /// A popped-out main chat or a window with no pick of its own (Settings, one closed under the palette) follows the main floor that's up.
    private func pickTarget(_ k: NSWindow?) -> PickTarget {
        // Popped out, the chat serves both floors: ⌘J picks for the one that's up (⌘N from it still copies Center's). Docked, it's the Center's
        let k = greenlight.chatOut && chatWindowLoaded && k === chatWindow ? nil : k
        if let c = l1Of(k) { return .center(c.l) }
        if let wid = termWins.first(where: { $0.value === k })?.key ?? (upstairs ? nil : 0) { return .terminal(wid) }
        return .center(nil)
    }
    /// A pick made for window `k` (the palette's), routed via `pickTarget(_:)`.
    func setPick(_ only: [String]?, window k: NSWindow?) {
        switch pickTarget(k) {
        case let .center(l): setPick(only, in: l)
        case let .terminal(wid):
            setTermOnly(wid, only)
            (termWins[wid]?.contentView as? WKWebView)?.callJS("window.term && term.only", [livePick(only, known: nil) ?? NSNull()])
        }
    }
    /// The project pick of window `k`, routed identically to `setPick(_:window:)`.
    func windowPick(_ k: NSWindow?) -> [String]? {
        switch pickTarget(k) {
        case let .center(l): return l.map(\.only) ?? mainOnly
        case let .terminal(wid): return termOnly(wid)
        }
    }
    var l1Only: [String]? { live(mainOnly) }  // nil until projects are listed
    /// A pick as the windows show it, against the listed projects: nil (all) until listed, and for a pick none of whose
    /// projects is still there. The pick itself stays as saved, so a project that comes back (its host's trees) is shown again.
    func live(_ only: [String]?) -> [String]? { projList.isEmpty ? nil : livePick(only, known: projList.compactMap { $0["id"] as? String }) }
    func picked(_ only: [String]?) -> [[String: Any]] { (only ?? []).compactMap { id in projList.first { $0["id"] as? String == id } } }
    /// The picked projects' "paths" or "repos"; nil: every project. Sorted: the tick compares it.
    func sel(_ only: [String]?, _ k: String) -> [String]? { only == nil ? nil : Array(Set(picked(only).flatMap { $0[k] as? [String] ?? [] })).sorted() }
    var currentTrees: [[String: Any]] { (lastTreesObj?["trees"] as? [[String: Any]]) ?? [] }
    /// Effective project filter for a window's raw `only` pick (#664). Falls back to `savedProjects` before trees load so narrowed windows stay scoped at launch.
    func projectScope(for only: [String]?) -> ProjectScope {
        let hostsPending = scopeHostsPending(treesObjPending: lastTreesObj?["hostsPending"] as? Bool ?? false,
                                             macSide: macSide, serverTrees: serverTreesObj != nil, localTrees: localTreesObj != nil)
        return resolveProjectScope(only: only, projList: effectiveProjList(), savedProjects: savedProjects,
                                   treesLoaded: lastTreesObj != nil, hostsPending: hostsPending)
    }
    var mainCenterOpenBeforeHide = false
    var mainBasementOpenBeforeHide = false
    var closingTermWins = Set<Int>()
    var isMainCenterOpen: Bool {
        (windowLoaded && (window.isVisible || window.isMiniaturized) && !(fsShare?.host === window && !upstairs))
            || viewWindows.values.contains { $0.isVisible || $0.isMiniaturized }
    }
    var isMainBasementOpen: Bool {
        termWins[0].map { ($0.isVisible || $0.isMiniaturized) && !(fsShare?.host === $0 && upstairs) } == true
    }
    /// True when any currently open window (or fallback main Center) is narrowed to a subset of projects.
    var hasNarrowedOpenWindow: Bool {
        if mainOnly != nil { return true }
        if l1s.values.contains(where: { $0.only != nil || ($0.down && $0.tid.flatMap(termOnly) != nil) }) { return true }
        return termWins.keys.contains { !closingTermWins.contains($0) && termOnly($0) != nil }
    }
    /// True once project lists and board/tree facts are loaded for every active host (or no window is narrowed / wait timed out), preventing cold-start away-hours leaks (#664).
    var isScopeReady: Bool {
        scopeInputsReady(hasNarrowed: hasNarrowedOpenWindow, projectsLoaded: projectsLoaded, macSide: macSide,
                         serverBoard: serverSnapObj != nil, serverTrees: serverTreesObj != nil, serverTreesDone: initialServerTreesDone,
                         localBoard: localSnapObj != nil, localTrees: localTreesObj != nil, localTreesDone: initialLocalTreesDone,
                         timedOut: Date().timeIntervalSince(greenlight.deskSince) >= Core.deskReadyWait)
    }
    /// Every currently open window and its project scope (for app-wide banners, menu bar count, glance, and click routing; #664).
    /// When no window is visible at all (menu-bar-only mode), falls back to the main Center's selection so All-projects behaviour stays unchanged.
    func openWindowScopes() -> [OpenWindowScope] {
        var out = [OpenWindowScope]()
        let hidden = NSApp?.isHidden == true
        let mainCenterOpen = hidden ? mainCenterOpenBeforeHide : isMainCenterOpen
        if mainCenterOpen {
            out.append(OpenWindowScope(target: .mainCenter, scope: projectScope(for: mainOnly)))
        }
        for l in l1s.values.sorted(by: { $0.id < $1.id }) {
            let centerScope = projectScope(for: l.only)
            if l.down, let tid = l.tid, termWins[tid] != nil, !closingTermWins.contains(tid) {
                let termScope = projectScope(for: termOnly(tid))
                if termScope == centerScope {
                    out.append(OpenWindowScope(target: .l1(l.id), scope: centerScope))
                } else {
                    out.append(OpenWindowScope(target: .terminal(tid), scope: termScope))
                }
            } else {
                out.append(OpenWindowScope(target: .l1(l.id), scope: centerScope))
            }
        }
        let mainBasementOpen = hidden ? mainBasementOpenBeforeHide : isMainBasementOpen
        if mainBasementOpen {
            out.append(OpenWindowScope(target: .terminal(0), scope: projectScope(for: termOnly(0))))
        }
        for wid in termWins.keys.sorted() where wid != 0 && basementOwner(wid) == nil && !closingTermWins.contains(wid) {
            out.append(OpenWindowScope(target: .terminal(wid), scope: projectScope(for: termOnly(wid))))
        }
        if out.isEmpty {
            out.append(OpenWindowScope(target: .mainCenter, scope: projectScope(for: mainOnly)))
        }
        return out
    }
    /// Which Center window is currently key (or owns the key window), for banner click/reply tie-breaking.
    func keyBannerTarget() -> OpenWindowScope.Target? {
        guard let k = keyCenterWindow else { return nil }
        if let l = l1Owning(k) { return .l1(l.id) }
        return .mainCenter
    }
    func syncGlance(pucks rows: [[String: Any]]? = nil, usage: [[String: Any]]?? = nil, tasks: [[String: Any]]? = nil, refreshPucks: Bool = true) {
        let scopes = openWindowScopes().map(\.scope)
        let scopesChanged = lastGlanceScopes != scopes
        let allPucks = rows ?? greenlight.pucks
        if let tasks { rawGlanceTasks = tasks }
        let scoped = (refreshPucks || scopesChanged) ? appScopedPucks(allPucks, scopes: scopes, trees: currentTrees) : nil
        let scopedTasks = (tasks != nil || refreshPucks || scopesChanged)
            ? appScopedTasks(rawGlanceTasks, scopes: scopes, pucks: allPucks, trees: currentTrees)
            : nil
        lastGlanceScopes = scopes
        let asked = appScopedAskedWorkspaces
        glance.update(pucks: scoped, usage: usage, tasks: scopedTasks, asked: asked)
        let desk = greenlight.currentDeskStatus(workingCount: glance.counts.working)
        if desk != glance.desk { glance.desk = desk }
    }
    func invalidateScopedSurfaces() {
        pushedBell = ""; pushedDecisions = ""; pushedDecisionsSig = ""
        for l in l1s.values { l.pushedDecisions = ""; l.pushedDecisionsSig = "" }
        syncGlance()
        if greenlight.inboxOpen || glancePop?.isShown == true { greenlight.objectWillChange.send() }
    }
    var l1Paths: [String]? { sel(l1Only, "paths") }
    var l1Repos: [String]? { sel(l1Only, "repos") }  // the dashboard matches them against its own fresh trees: l1Paths is only as new as the last trees
    var l1Dirs: [String]? { sel(l1Only, "dirs") }
    func canShowDash(for web: WKWebView) -> Bool { canShowDashboard(only: l1(web).map(\.only) ?? mainOnly, projectsLoaded: projectsLoaded) }
    func pushPaths(to web: WKWebView) {
        let o = l1(web).map { live($0.only) } ?? l1Only
        web.callJS("window.mc && mc.paths", [sel(o, "paths") ?? NSNull(), sel(o, "repos") ?? NSNull(), sel(o, "dirs") ?? NSNull()])
    }
    func syncDashPaths() {
        let json = { (v: [String]?) in v.flatMap { try? JSONSerialization.data(withJSONObject: $0) }.flatMap { String(data: $0, encoding: .utf8) } ?? "null" }
        let mainKey = "\(json(l1Paths)), \(json(l1Repos)), \(json(l1Dirs))", mainChanged = pushedRepos != mainKey
        if mainChanged { pushedRepos = mainKey }
        for web in mainWebs {
            let id = ObjectIdentifier(web)
            if waitingDash.contains(id), canShowDash(for: web) {
                waitingDash.remove(id); readyDash.insert(id)
                pushPaths(to: web)
                if let snap = dashSnapObj { web.callJS("window.mc && mc.update", [snap]) }
            } else if mainChanged, readyDash.contains(id) {
                pushPaths(to: web)
            }
        }
        for l in l1s.values {
            let id = ObjectIdentifier(l.web), o = live(l.only)
            let key = "\(json(sel(o, "paths"))), \(json(sel(o, "repos"))), \(json(sel(o, "dirs")))", changed = l.pushedRepos != key
            if changed { l.pushedRepos = key }
            if waitingDash.contains(id), canShowDash(for: l.web) {
                waitingDash.remove(id); readyDash.insert(id)
                pushPaths(to: l.web)
                if let snap = dashSnapObj { l.web.callJS("window.mc && mc.update", [snap]) }
            } else if changed, readyDash.contains(id) {
                pushPaths(to: l.web)
            }
        }
    }
    func refreshProjects() {
        let trees = (lastTreesObj?["trees"] as? [[String: Any]]) ?? []
        if let rawHosts = lastTreesObj?["repoHosts"] {
            repoHosts = mergeRepoHostMaps(repoHosts, parseRepoHosts(rawHosts))
        }
        var byPath = [String: String](), byName = [String: String]()
        for t in trees where t["nativeHost"] as? Bool != false {
            if let path = t["path"] as? String, !path.isEmpty {
                let h = (t["_runHost"] as? String) ?? host
                byPath[path] = h
                if t["main"] as? Bool != true, let n = t["name"] as? String, !n.isEmpty { byName[n] = h }
            }
        }
        treeHostByPath = byPath
        treeHostByName = byName
        rebuildWorkspaceHostIndex()
        projList = buildProjectList(saved: savedProjects, trees: trees, dark: isDark, fallback: lastTreesObj == nil)
        let prevLoaded = projectsLoaded
        projectsLoaded = true
        syncL1()
        syncDashPaths()
        let pSig = Core.jsonKey(["p": projList, "byPath": byPath, "byName": byName, "hosts": repoHosts.mapValues { "\($0.mode):\($0.target)" }])
        if !prevLoaded || pSig != lastProjectsSig {
            lastProjectsSig = pSig
            invalidateScopedSurfaces()
        }
        syncHostForActiveWindows(clearOnChange: false)
        ensureLocalDashIfNeeded()
    }
    /// Chief's scope: the main window's floor that's up, by its own pick (the Center's mc.paths, or its Basement's term.only: terminal
    /// window 0's), while that window (on either floor) or one of its views is up. By `upstairs`, not visibility: full screen keeps Center up
    /// under its Basement. Read straight from the pick: nothing to wait on, and no answer from a window you've left.
    /// ponytail: Chief's host comes from the Center's pick, so the Basement's pick scopes it only as basementScopesChief allows (else the
    /// Center's). A terminal New window has no Chief of its own (while only it is up, Chief sees every project)
    var pickScope: String? {
        if let o = live(termOnly(0)), basementScopesChief(upstairs: upstairs, basementShown: termWins[0]?.isVisible == true, centerNarrowed: l1Only != nil,
                                                          chiefHost: greenlight.chatHost, basementHost: resolveProjectHost(only: o, projList: effectiveProjList(), savedProjects: savedProjects, repoHosts: repoHosts)) {
            return scope(o)
        }
        return windowScope(paths: l1Paths, repos: l1Repos, shown: window.isVisible || termWins[0]?.isVisible == true || viewWindows.values.contains(where: \.isVisible))
    }
    func l1Title(_ project: String) -> String { project.isEmpty ? greenlight.name : "\(greenlight.name) · \(project)" }
    func syncL1() {
        for (f, raw) in [(l1Floor, mainOnly)] + l1s.values.map({ ($0.floor, $0.only) }) {
            let chip = projectChip(only: raw, projList: projList, projectsLoaded: projectsLoaded)
            if f.project != chip.text { f.project = chip.text }
            if f.colors != chip.colors { f.colors = chip.colors }
        }
    }
    /// Open projects, for L1 window `l` (nil: the main one), shown in `web` when that's one of the main one's detached views: the window you're in.
    func l1Pick(here: Bool = true, in l: L1? = nil, on web: WKWebView? = nil) {
        let shownList = projectsLoaded ? projList : buildProjectList(saved: savedProjects, trees: [], dark: isDark, fallback: true)
        let o = l == nil ? l1Only : live(l!.only)
        let view = l == nil ? web.flatMap { w in viewWindows.values.contains { $0.contentView === w } ? w : nil } : nil
        if l == nil, view == nil, !window.isVisible { frontMain() }  // the main window, closed: up again, or its dialog opens unseen
        (l?.web ?? view ?? fluid).callJS("window.mc && mc.pickProjects", [shownList, o ?? NSNull(), here])
    }

    // MARK: more Greenlight Center windows (L1's Open projects → New window): each with its own projects and its own Chief (Core(session:)),
    // remembered in l1Windows. Its close button ends that conversation, as a terminal New window's kills its shells. The main one is `window`.

    final class L1 {
        let id: Int, w: NSWindow, web: WKWebView, c: Core, chat: NSHostingView<ChatView>, split = Split(), floor = FloorState(), slot = App.chatPane()
        var only: [String]?, picked = [String](), pickOpen = false, pushedRepos = "", pushedChat = "", pushedDecisions = "", pushedDecisionsSig = ""
        var chatWin: NSWindow?  // its chat's own window, once popped out
        /// Its chat pane hidden (the page's chat toggle, ⌘⇧C), as the main window's chatHidden.
        var chatHidden: Bool { didSet { ud.set(chatHidden, forKey: App.L1.hiddenKey(id)) } }
        static func hiddenKey(_ id: Int) -> String { "chatPaneHidden-\(id)" }
        var tid: Int?  // its own Basement's terminal window id (issue 450), once a trip down has made it
        var down = false  // its Basement is the floor that's up (l1Down / l1Up), for ⌘⇧T in its popped-out chat: in full screen both are on screen
        init(_ id: Int, _ w: NSWindow, _ web: WKWebView, _ c: Core, _ only: [String]?) {
            self.id = id; self.w = w; self.web = web; self.c = c; self.only = only
            chatHidden = ud.bool(forKey: App.L1.hiddenKey(id))
            chat = NSHostingView(rootView: ChatView(c: c)); chat.sizingOptions = []
        }
        var chatShown: Bool { c.chatOut ? chatWin?.isVisible == true : w.isVisible && !slot.isHidden }
    }
    var l1s = [Int: L1]()
    func l1(_ web: WKWebView?) -> L1? { l1s.values.first { $0.web === web } }
    func l1(of w: NSWindow?) -> L1? { w.flatMap { w in l1s.values.first { $0.w === w } } }  // the second Center window `w` is, if it is one
    func saveL1s() { ud.set(l1s.values.sorted { $0.id < $1.id }.map { l in l.only.map { ["id": l.id, "only": $0] as [String: Any] } ?? ["id": l.id] }, forKey: "l1Windows") }
    /// Its Chief's scope: its projects, the whole time it's open (it's a window: it closes rather than hides).
    func scope(_ only: [String]?) -> String? { let o = live(only); return windowScope(paths: sel(o, "paths"), repos: sel(o, "repos"), shown: true) }

    @discardableResult
    func makeL1(_ id: Int, only: [String]?, from: NSWindow? = nil, present: Bool = true) -> L1 {
        let w = CenterWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800), styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
        w.backgroundColor = dsDynamic(DS.Palette.bgCanvas); w.titleVisibility = .hidden; w.isReleasedWhenClosed = false
        w.minSize = NSSize(width: App.paneMinWidth, height: 520); w.delegate = self
        let c = Core(session: id), l = L1(id, w, makeWeb(), c, only)
        c.serverConnected = greenlight.serverConnected
        c.syncChatHost(resolveProjectHost(only: live(only) ?? only, projList: effectiveProjList(), savedProjects: savedProjects, repoHosts: repoHosts))
        ensureLocalDashIfNeeded()
        c.follow(greenlight)
        c.$hint.receive(on: RunLoop.main).sink { [weak self, weak c] t in if let self, let c { self.hint(t, from: c) } }.store(in: &c.subs)  // its hover hints, by the cursor too
        c.scope = { [weak self, weak l] in l.flatMap { self?.scope($0.only) } }
        c.visibleScopes = { [weak self] in self?.openWindowScopes().map(\.scope) ?? [.all] }
        c.ownScope = { [weak self, weak l] in guard let self, let l else { return .all }; return self.projectScope(for: l.only) }
        c.treesProvider = { [weak self] in self?.currentTrees ?? [] }
        c.scopeReady = { [weak self] in self?.isScopeReady ?? true }
        c.onActive = { [weak self] in self?.noteCheckInAction() }
        c.onAnswer = { [weak self, weak l] q, text, state, why in
            guard let self, let l else { return }
            let ws = q.targetWorkspaces
            if state == "failed" || state == "stale" { self.pushDecisionsIfNeeded() }
            l.web.callJS("window.mc && mc.answerState", [["id": q.id.uuidString, "ws": ws, "q": q.text, "text": text, "options": q.options, "state": state,
                                                          "why": why as Any? ?? NSNull()].merging(l.c.hostFields(q)) { $1 }])
        }
        c.popoverShown = { [weak l] in NSApp.isActive && l?.chatShown == true }  // as the main chat's: on screen while you're in the app is seen
        c.popChat = { [weak self, weak l] out in if let l { self?.popChat(l, out: out) } }
        c.light = { [weak self, weak l] names, open in
            guard let self, let l else { return }
            l.picked = names.reduce(into: []) { if !$0.contains($1) { $0.append($1) } }
            l.pickOpen = open
            self.pushPicks(l.web)
        }
        c.openPage = { [weak l] name in
            guard name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return }
            l?.web.callJS("window.mc && mc.openPage", [name])
        }
        let downHere: (String) -> Void = { [weak self, weak w] p in self?.toWorkspace(p, from: w) }  // up comes back to this window, as its floor bar
        c.openBasement = downHere; c.openConsole = downHere  // its voice stage's board links (the canvas draws no board), and its Chief's [console: …]
        c.dockWorkspace = { [weak l] name in
            guard name.range(of: #"^[\w.@+/-]{1,200}$"#, options: .regularExpression) != nil else { return }
            l?.web.callJS("window.mc && mc.dock", [name])
        }
        c.unattach = { [weak l] key in
            l?.web.callJS("window.mc && mc.undock", [key])
        }
        l.floor.at = "greenlight"
        let go: (String) -> Void = { [unowned self] f in  // down to its own Basement or Pipe (issue 450); ponytail: a cut, the ride is the main window's
            if let l = l1s[id] { l1Down(l, to: f) } }
        floorGo[ObjectIdentifier(w)] = (l.floor, go)
        floorBar(w, Floors(s: l.floor, look: greenlight.chromeLook, pick: { [weak self, weak l] in if let l { self?.l1Pick(in: l) } }, go: go))
        l1s[id] = l; syncL1(); invalidateScopedSurfaces()
        let sp = l.split
        sp.isVertical = true; sp.dividerStyle = .thin; sp.delegate = self
        l.slot.isHidden = l.chatHidden || c.chatOut
        sp.addArrangedSubview(l.web); sp.addArrangedSubview(l.slot)
        sp.setHoldingPriority(.defaultLow, forSubviewAt: 0); sp.setHoldingPriority(.defaultLow + 1, forSubviewAt: 1)
        for (v, wd, pr) in [(l.web, 480, NSLayoutConstraint.Priority.defaultHigh + 1), (l.slot, 320, .defaultHigh)] as [(NSView, CGFloat, NSLayoutConstraint.Priority)] {
            let k = v.widthAnchor.constraint(greaterThanOrEqualToConstant: wd); k.priority = pr; k.isActive = true
        }
        w.contentView = sp
        let saved = savedFrame(UserDefaults.standard.string(forKey: "NSWindow Frame \(l1FrameName(id))"))  // AppKit's, never --uitest's ud
        if saved == nil {
            if let src = from ?? (window.isVisible ? window : nil) {  // cascaded off the one you asked from, on its screen
                w.setFrame(cascadeFrame(src.frame, min: w.minSize, in: (src.screen ?? NSScreen.main)?.visibleFrame), display: false)
            } else { w.center() }
        }
        w.setFrameAutosaveName(l1FrameName(id))  // applies AppKit's copy, rescaled onto the focused screen: put it back as saved
        if let f = saved { w.setFrame(f, display: false); onScreen(w) }
        App.widen(w, to: w.minSize.width, display: false)
        sp.layoutSubtreeIfNeeded()
        App.defaultDivider(sp)
        if !uitest { sp.autosaveName = l1FrameName(id, "chatSplit") }  // AppKit keeps it where --uitest's ud can't remove it
        placeChat(l, present: present)
        loadFluid(l.web)
        return l
    }
    /// An L1's chat, as the main window's (placeChat): in its pane or its own window, and hidden while `hidden`.
    func placeChat(_ l: L1, present: Bool = true) {
        let out = l.c.chatOut, home = out ? l1ChatWindow(l).contentView! : l.slot
        if l.chat.superview !== home { App.dock(l.chat, in: home) }
        let pane = !out && !l.chatHidden
        l.w.minSize = App.centerMinSize(pane: pane)
        if pane { App.widen(l.w, to: App.paneMinWidth, display: l.w.isVisible) }
        if l.slot.isHidden == pane {
            l.slot.isHidden = !pane
            l.split.adjustSubviews(); l.split.layoutSubtreeIfNeeded()
        }
        if pane && l.slot.frame.width < 320 { App.defaultDivider(l.split) }  // a restored collapse comes back a sliver
        if out && !l.chatHidden { if present { l1ChatWindow(l).makeKeyAndOrderFront(nil) } } else if out { l.chatWin?.orderOut(nil) }
        if !l.chatHidden { l.c.missed = 0 }
        tick()  // its page's chat toggle
        scheduleSessionSave()
    }
    func l1ChatWindow(_ l: L1) -> NSWindow {
        if let w = l.chatWin { return w }
        let w = makeChatWindow(l1Title(l.floor.project), frame: l1FrameName(l.id, "chat")); l.chatWin = w
        return w
    }
    func setChat(_ l: L1, hidden: Bool) {
        if !l.c.prompting { l.c.hint = "" }  // a hovered control going away sends no hover-exit
        l.chatHidden = hidden
        placeChat(l)
    }
    func popChat(_ l: L1, out: Bool) {
        if !l.c.prompting { l.c.hint = "" }  // the pop knob moves out from under the cursor
        l.c.chatOut = out
        if !out { l.chatWin?.orderOut(nil) }
        l.chatHidden = false
        placeChat(l)
        if !out { l.w.makeKeyAndOrderFront(nil) }  // back on its window's right wall
    }
    /// Where AppKit keeps an L1 window's frame (and its chat divider): the app's standard defaults, which every --uitest run of one binary shares
    /// while their ids all start at 1, so a run's are its own there.
    func l1FrameName(_ id: Int, _ kind: String = "main") -> String { uitest ? "\(kind)-\(uitestSuiteName ?? "")-\(id)" : "\(kind)-\(id)" }
    /// A saved frame on a monitor that's gone: back on the main screen (multi-monitor setups unplug).
    func onScreen(_ w: NSWindow) {
        let f = fitOnScreen(w.frame, screens: NSScreen.screens.map(\.visibleFrame))
        if f != w.frame { w.setFrame(f, display: false) }
    }
    func newL1(_ only: [String]?, from: NSWindow?) {
        // never a closed window's id: its chat-<n> cleanup is one ssh that may not have landed (host asleep) or may land late
        let id = max(ud.integer(forKey: "l1Next"), (l1s.keys.max() ?? 0) + 1)
        ud.set(id + 1, forKey: "l1Next")
        let l = makeL1(id, only: only, from: from)
        saveL1s()
        revealOnPaint(l.w, l.web)
        presentWindow(l.w)
        scheduleSessionSave()
    }
    func reopenL1s() {
        guard !selftest else { return }  // not your windows and their chat-<n>
        let saved = ud.array(forKey: "l1Windows") as? [[String: Any]] ?? []
        for d in saved { if let id = d["id"] as? Int, id > 0 { let l = makeL1(id, only: livePick(d["only"] as? [String], known: nil)); revealOnPaint(l.w, l.web); l.w.orderFront(nil) } }
    }
    /// The close button: its conversation goes, with its transcript and its open questions in the decision record (chat.py new).
    func closeL1(_ l: L1) {
        l.c.closed = true
        l.c.abandonPendingAnswers(reason: "window closed before sending")
        l.c.queue = []; l.c.proc?.terminate(); l.c.run = nil  // its turn's late result writes nothing (onExit checks run)
        if !l.c.voice.idle { l.c.voice.stopAll() }
        l.c.recorder?.stop(); l.c.recorder = nil; l.c.recording = nil
        l.c.cancelPlans()
        for work in l.c.launchWorks.values { work.cancel() }
        l.c.launchWorks.removeAll(); l.c.toastListeners.removeAll()
        let h = l.c.chatHost, p = hostPaths(for: h)
        ssh("\(l.c.chief(on: h)) stop; \(l.c.chief(on: h)) new; cd \(shellPath(p.home)) && rm -rf chat-\(l.id)", on: h)
        if h != host {
            ssh("\(l.c.chief(on: host)) stop; \(l.c.chief(on: host)) new; cd \(shellPath(greenlightHome)) && rm -rf chat-\(l.id)", on: host)
        }
        [l.c.transcriptFile, l.c.questionsURL].forEach { try? FileManager.default.removeItem(at: $0) }
        l.c.cancelPendingDraftAndScrollSaves()
        [l.c.meterKeys.context, l.c.meterKeys.window, l.c.pendingKey, l.c.lostKey, l.c.draftKey, l.c.scrollKey].forEach { ud.removeObject(forKey: $0) }  // no stale defaults (ids aren't reused)
        let wid = ObjectIdentifier(l.web); readyDash.remove(wid); waitingDash.remove(wid); paintedWebs.remove(wid)  // a freed view's id comes back
        l.web.configuration.userContentController.removeScriptMessageHandler(forName: "mc")  // it retains self
        if hintCore === l.c { hintCore = nil; showTab("") }  // closed mid-hover: its hover-exit won't come
        dropShare(l.w); floorGo[ObjectIdentifier(l.w)] = nil
        preZoomFrames[ObjectIdentifier(l.w)] = nil; preFullScreen[ObjectIdentifier(l.w)] = nil
        l.c.subs.removeAll(); l1s[l.id] = nil; saveL1s()
        l.w.setFrameAutosaveName(""); NSWindow.removeFrame(usingName: l1FrameName(l.id))
        l.split.autosaveName = nil; ud.removeObject(forKey: "NSSplitView Subview Frames \(l1FrameName(l.id, "chatSplit"))")
        if let cw = l.chatWin { preZoomFrames[ObjectIdentifier(cw)] = nil; preFullScreen[ObjectIdentifier(cw)] = nil; cw.delegate = nil; cw.orderOut(nil); cw.setFrameAutosaveName(""); l.chatWin = nil }
        NSWindow.removeFrame(usingName: l1FrameName(l.id, "chat"))
        [App.L1.hiddenKey(l.id), Core.chatOutKey(l.id)].forEach { ud.removeObject(forKey: $0) }
        removeDashState(key: "l1:\(l.id)")
        closeL1Basement(l)
        invalidateScopedSurfaces()
        scheduleSessionSave()
    }

    // MARK: a second Center's own Basement (issue 450): its floors are its own, the main window's are never touched

    /// Its Basement: a terminal window that opens on its projects, then keeps a pick of its own (as the main window's does), remembered
    /// in termWindows under its id so a relaunch reattaches its tabs. Made on its first trip down; `f` the floor it opens on (nil: Settings').
    func l1Basement(_ l: L1, floor f: String?, ws: (path: String, resume: [String: String])? = nil) -> (w: NSWindow, tid: Int) {
        if let t = l.tid, let w = termWins[t] { return (w, t) }
        let saved = ud.array(forKey: "termWindows") as? [[String: Any]] ?? []
        let tid: Int
        if let t = saved.first(where: { $0["l1"] as? Int == l.id })?["id"] as? Int { tid = t } else {
            tid = nextTermId(saved)
            var d = termEntry(tid, l.only); d["l1"] = l.id
            ud.set(saved + [d], forKey: "termWindows")
        }
        l.tid = tid
        pendingFloor[tid] = f ?? (greenlight.termOpens == "basement" ? "basement" : "pipe")  // before the page loads: its sidebar's there from the first frame
        if let ws { pendingTermLaunch[tid] = ws }
        let w = makeTermWindow(tid, only: termOnly(tid))
        w.minSize = l.w.minSize  // one size for both floors, as the main window's
        return (w, tid)
    }
    /// The second Center whose Basement or popped-out chat window `k` is, or `k` itself: its floors are the ones ⌘⇧T / ⌘⇧G switch.
    func l1Owning(_ k: NSWindow?) -> L1? { basementOwner(termWins.first { $0.value === k }?.key) ?? centerL1(k) }
    /// The second Center whose Basement terminal window `wid` is, if it is one.
    func basementOwner(_ wid: Int?) -> L1? { wid.flatMap { t in l1s.values.first { $0.tid == t } } }
    /// Down from a second Center to its own Basement, which takes its frame while it steps aside: on floor `f` (nil: as it was), on `ws`
    /// (a Basement button's workspace and its agent's session) or else, with `follow`, on the tab of the workspace the Center's keys act
    /// on (as followDown: never a new tab). A page still loading gets the floor and the workspace in its ready handler.
    func l1Down(_ l: L1, to f: String? = "basement", ws: (path: String, resume: [String: String])? = nil, follow: Bool = true) {
        let existed = l.tid.flatMap { termWins[$0] } != nil
        let claimsBefore = standbyTermClaims
        let (w, tid) = l1Basement(l, floor: f, ws: ws), web = w.contentView as? WKWebView
        let bootedNow = !existed && standbyTermClaims != claimsBefore
        l.down = true
        if !bootedNow {
            if let f { pendingFloor[tid] = f }
            if let ws { pendingTermLaunch[tid] = ws }
            // 2: restored. Before that (its script runs before its ready) the floor stays pending, or ready would open the default over it
            web?.callJS("window.term && ((v, c, p, r) => (v && term.opens(v, c), p && term.ws(p, r), term.isRestored?.() ? 2 : 1))",
                        [f ?? NSNull(), !w.isVisible, ws?.path ?? NSNull(), ws?.resume ?? [:]]) { [weak self] r, _ in
                guard let n = r as? Int, n > 0, let self else { return }
                if n == 2 { pendingFloor[tid] = nil }
                if ws != nil { pendingTermLaunch[tid] = nil }  // the page has it
            }
        }
        if follow, ws == nil { followDown(l.web, into: web) }
        if l.w.isVisible { hand(w, from: l.w); stepAside(l.w) }  // already down (its Chief's [console:]): the Basement keeps its own frame
        if Date().timeIntervalSince(treesFreshAt) > 5 { pushTrees() }  // the sidebar as Center has it, as basement()
        if let web { revealOnPaint(w, web) }
        presentWindow(w)
        if !uitest { web?.evaluateJavaScript("window.term && term.focus()") }  // safety-ok: a constant, as basement()
        scheduleSessionSave()
    }
    /// Up from a second Center's Basement to that Center, which takes its frame and rings the workspace of the tab you were on (followUp).
    func l1Up(_ l: L1) {
        l.down = false
        guard let t = l.tid, let w = termWins[t], w.isVisible else { presentWindow(l.w); scheduleSessionSave(); return }  // already up
        followUp(w.contentView as? WKWebView, into: l.web)
        hand(l.w, from: w); stepAside(w)
        presentWindow(l.w)
        scheduleSessionSave()
    }
    /// Its Basement goes with it, its shells too (as a New window's close button), forgotten at once (a quit before its page answers
    /// leaves nothing to reopen). One a relaunch never made (no trip down since): its saved layout's sessions end as its page's would.
    func closeL1Basement(_ l: L1) {
        let saved = ud.array(forKey: "termWindows") as? [[String: Any]] ?? []
        ud.set(saved.filter { $0["l1"] as? Int != l.id }, forKey: "termWindows")
        if let t = l.tid, termWins[t] != nil { return closeTermWindow(t) }
        for d in saved where d["l1"] as? Int == l.id {
            guard let t = d["id"] as? Int else { continue }
            App.layoutPanes(try? Data(contentsOf: termState(t))).forEach { endSession($0, wid: t) }
            try? FileManager.default.removeItem(at: termState(t))
        }
    }
    /// A saved layout's panes (terminals-<id>.json: tabs [{ws, tree}], a tree's leaves {s, keep?}) as a live page's closeAll lists them:
    /// [{session, ws, keep}].
    static func layoutPanes(_ d: Data?) -> [[String: Any]] {
        guard let d, let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return [] }
        func leaves(_ n: Any?) -> [[String: Any]] {
            guard let n = n as? [String: Any] else { return [] }
            if let s = n["s"] as? String { return [["session": s, "keep": n["keep"] as? Bool ?? false]] }
            return (n["kids"] as? [Any] ?? []).flatMap(leaves)
        }
        return (o["tabs"] as? [[String: Any]] ?? []).flatMap { t in leaves(t["tree"]).map { $0.merging(["ws": t["ws"] as? String ?? ""]) { a, _ in a } } }
    }
    /// A closing window's pane `p` ({session, ws, keep?}): its tmux session ends, unless it's an agent's own (keep) or another window shows it.
    func endSession(_ p: [String: Any], wid: Int) {
        guard let s = p["session"] as? String, s.range(of: #"^mc-[\w-]{1,64}$"#, options: .regularExpression) != nil,
              App.closeEnds(p, session: s, held: { self.heldElsewhere($0, except: { $0.hasPrefix("\(wid):") }) }),
              let at = paneTarget(p["ws"] as? String ?? "") else { return }
        if !termBridge.killSession(host: at.host, session: s) { ssh("\(App.tmux) kill-session -t \(shellQuote("=" + s)) 2>/dev/null", on: at.host) }
    }

    // MARK: the T orb and its terminal: login shells in tabs in their own window; the close button keeps them

    let orbState = OrbState()
    lazy var termOrb: NSPanel = {
        let p = floatPanel(NSSize(width: 64, height: 64))
        p.hasShadow = false  // the faces draw their own (and the green light its glow)
        let h = FloatHost(rootView: OrbFace(s: orbState))
        h.onPress = { [weak self] in self?.orbState.pressed = $0 }
        h.draggable = true
        h.onClick = { [weak self] in self?.flipFloors() }
        orbState.tap = h.onClick
        h.onMoved = { [weak self] in self?.saveOrb(self?.termOrb, "termOrbOff") }
        h.inside = { [weak self] in self?.orbArea }
        p.contentView = h
        return p
    }()
    var ptys = [String: Pty]()  // one shell per tab, by "window:tab"
    var ptyWs = [String: String]()  // the worktree each pane opened on ("window:tab" → its ws): Core.typed hears keys by worktree
    var ptySession = [String: String]()  // the tmux session each of those attached ("window:tab" → mc-…)
    var ptyCleanup = [String: () -> Void]()  // cancels mux/bridge watchdog & releases SshMux slot when a pane stops
    var ptySize = [String: (cols: Int, rows: Int)]()  // latest grid size per pane, kept for direct fallback retries
    var ptyPendingIn = [String: [String]]()  // pre-first-byte "in" payloads replayed if bridge/mux falls back to direct Pty
    let sshMux = SshMux()
    let termBridge = TermBridgePool()
    let termFeedBatcher = TermFeedBatcher()
    let termMetadata = TermMetadataCache()
    let localTmux = LocalTmux()
    var preopenedPanes = [Int: PreopenedPane]()  // cold-load pre-forked first PTYs keyed by window id
    var standbyTermWeb: WKWebView?
    var standbyTermReady = false
    var standbyTermSig = ""
    var standbyTermWork: DispatchWorkItem?
    var standbyTermClaims = 0
    private var lastSavedTermStateData = [Int: Data]()
    var termSaveWork = [Int: DispatchWorkItem]()  // internal for PerfTests: a held save's work item
    let termSaveQ = DispatchQueue(label: "greenlight.termsave", qos: .utility)  // the one queue every layout write and delete goes through, in order
    var termSaveImmediate = unittest  // --unittest writes on the spot; PerfTests turns it off to drive the queued path

    /// Persists a terminal window's layout off MainActor (deduplicated + coalesced per window, flushed synchronously on quit / `--unittest`).
    func saveTermState(wid: Int, state: Any) {
        guard let data = try? JSONSerialization.data(withJSONObject: state, options: [.sortedKeys]) else { return }
        if lastSavedTermStateData[wid] == data { return }
        lastSavedTermStateData[wid] = data
        let url = termState(wid)
        if termSaveImmediate {
            try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            try? data.write(to: url, options: .atomic)
            return
        }
        termSaveWork[wid]?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.termSaveWork[wid] = nil
            self.termSaveQ.async {
                try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
                try? data.write(to: url, options: .atomic)
            }
        }
        termSaveWork[wid] = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }

    func flushTermStates() {
        for wid in Array(termSaveWork.keys) { writeHeldTermState(wid) }
        termSaveQ.sync {}
    }
    /// The layout file as the page last saved it: a write still held back (or in flight) lands first. Never a copy kept in memory:
    /// the file is the one source, so a layout written there by anything else since is what a reloaded page restores.
    func termStateOnDisk(_ wid: Int) -> Any? {
        writeHeldTermState(wid)
        return (try? Data(contentsOf: termState(wid))).flatMap { try? JSONSerialization.jsonObject(with: $0) }
    }
    /// Writes a held save now, on termSaveQ behind any write already queued, so the newest layout lands last; returns once
    /// every queued write (held or not) is on disk.
    private func writeHeldTermState(_ wid: Int) {
        let work = termSaveWork.removeValue(forKey: wid)
        work?.cancel()
        let held = work == nil ? nil : lastSavedTermStateData[wid]
        let url = termState(wid)
        termSaveQ.sync {
            guard let held else { return }
            try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            try? held.write(to: url, options: .atomic)
        }
    }
    func stopPty(_ id: String, killSession: Bool = false, keepPendingIn: Bool = false) {
        let parts = id.split(separator: ":", maxSplits: 1)
        if parts.count == 2, let wid = Int(parts[0]), let tid = Int(parts[1]), let web = termWins[wid]?.contentView as? WKWebView {
            termFeedBatcher.clear(web: web, tid: tid)
        }
        ptyCleanup.removeValue(forKey: id)?()
        ptySize[id] = nil; ptyWs[id] = nil  // every stop (close, reload, a window closing) forgets the pane's worktree
        if !keepPendingIn { ptyPendingIn[id] = nil }
        let session = ptySession[id]
        if termBridge.hasPane(id) { termBridge.close(id: id, session: session, kill: killSession) }
        ptys.removeValue(forKey: id)?.stop()
    }
    /// Whether closing a pane ends its tmux session: not when another pane still shows it (`held`), nor when the page attached
    /// it to an agent's own session (`keep`): closing that tab detaches and the agent keeps running.
    static func closeEnds(_ b: [String: Any], session: String?, held: (String) -> Bool) -> Bool {
        b["keep"] as? Bool != true && session.map { !held($0) } ?? false
    }
    /// Whether a pane other than `key` (any window) still shows this session: a workspace page's Basement button can attach
    /// an agent's session that another window already has open, and closing one of them must not kill the agent in the other.
    func heldElsewhere(_ session: String, except key: (String) -> Bool) -> Bool {
        ptySession.contains { !key($0.key) && $0.value == session && (ptys[$0.key] != nil || termBridge.hasPane($0.key)) }
    }
    /// Terminal windows by id: 0 is the orb's (every project, its close button hides it); the rest you made with
    /// New window (some projects, its close button kills its shells), remembered in termWindows.
    var termWins = [Int: NSWindow]()
    var wantFloor: String?  // the floor Greenlight's indicator asked for, if the terminal page wasn't loaded yet
    var pendingFloor = [Int: String]()  // a second Center's Basement's floor, asked for before its page had loaded (l1Down)
    var floors = [Int: FloorState]()  // each terminal window's floor indicator
    var floorGo = [ObjectIdentifier: (FloorState, (String) -> Void)]()  // every window with floors (L1's too): where it is, how it rides; ⌘↑/⌘↓ use it
    lazy var termWindow: NSWindow = makeTermWindow(0, only: termOnly(0))  // the orb's window shows all projects unless you narrowed it
    var termWebs: [WKWebView] { termWins.values.compactMap { $0.contentView as? WKWebView } }
    func termId(_ web: WKWebView?) -> Int? { termWins.first { $0.value.contentView === web }?.key }
    func termState(_ wid: Int) -> URL { support.appendingPathComponent(wid == 0 ? "terminals.json" : "terminals-\(wid).json") }
    var projectsFile: URL { support.appendingPathComponent("projects.json") }
    private var savedProjectsCacheKey: (ino: UInt64, mtimeSec: Int, mtimeNsec: Int, size: Int64)?
    private var savedProjectsCacheLoaded = false
    private var savedProjectsCache: [[String: Any]] = []
    /// Cached `projects.json` keyed on `(ino, mtime_ns, size)` so 1Hz/5s lookups never hit disk synchronously on MainActor.
    var savedProjects: [[String: Any]] {
        let path = projectsFile.path
        let curKey = fileStatKey(path)
        if savedProjectsCacheLoaded && (savedProjectsCacheKey.map { k in curKey.map { $0 == k } ?? false } ?? (curKey == nil)) {
            return savedProjectsCache
        }
        let parsed = (try? Data(contentsOf: projectsFile)).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [[String: Any]] } ?? []
        savedProjectsCacheKey = curKey
        savedProjectsCacheLoaded = true
        savedProjectsCache = parsed
        return parsed
    }
    func invalidateSavedProjectsCache() { savedProjectsCacheLoaded = false; savedProjectsCacheKey = nil }
    /// The projects ([{id, name, repos, dirs, dir?}]) from Settings › Projects: checked, saved, sent to every terminal window.
    @discardableResult
    func saveProjects(_ any: Any?) -> Bool {
        let dir = #"^/[\w./@+-]{1,300}$"#
        guard let list = any as? [[String: Any]], list.count <= 100, list.allSatisfy({ p in
            (p["id"] as? String)?.range(of: #"^p\w{1,40}$"#, options: .regularExpression) != nil && (p["name"] as? String)?.count ?? 0 <= 80
            && (p["repos"] as? [String])?.count ?? 999 <= 500 && ((p["dirs"] as? [String]).map { $0.count <= 100 && $0.allSatisfy { $0.range(of: dir, options: .regularExpression) != nil && !$0.contains("..") } } ?? false)
            && (p["dir"] == nil || (p["dir"] as? String).map { $0.range(of: dir, options: .regularExpression) != nil && !$0.contains("..") } ?? false)  // the default folder
        }), JSONSerialization.isValidJSONObject(list), let d = try? JSONSerialization.data(withJSONObject: list) else { return false }
        try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        try? d.write(to: projectsFile, options: .atomic)
        savedProjectsCache = list
        savedProjectsCacheKey = fileStatKey(projectsFile.path)
        savedProjectsCacheLoaded = true
        termWebs.forEach { $0.callJS("term.projects", [list]) }
        if projectsLoaded { refreshProjects() }
        return true
    }
    func standbySignature() -> String {
        let pagePath = page("terminal")?.path ?? ""
        let home = isLocalHost(host) ? NSHomeDirectory() : ""
        return "\(pagePath)|\(devName ?? "")|\(host)|\(home)"
    }
    func scheduleStandbyTermWeb(after delay: TimeInterval = 0.4) {
        guard !unittest else { return }
        standbyTermWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.standbyTermWork = nil
            self?.warmStandbyTermWeb()
        }
        standbyTermWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }
    func makeTermWeb(frame: NSRect) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.userContentController.add(self, name: "term")
        UITestServer.installErrorCollector(cfg)
        let web = WKWebView(frame: frame, configuration: cfg)
        Diag.track(web)
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        return web
    }
    func warmStandbyTermWeb() {
        guard !unittest, standbyTermWeb == nil, page("terminal") != nil else { return }
        let web = makeTermWeb(frame: NSRect(x: 0, y: 0, width: 760, height: 460))
        standbyTermWeb = web
        standbyTermReady = false
        standbyTermSig = standbySignature()
        loadTerm(web, only: nil, standby: true)
    }
    func discardStandbyTermWeb() {
        standbyTermWork?.cancel(); standbyTermWork = nil
        let web = standbyTermWeb
        standbyTermWeb = nil
        standbyTermReady = false
        standbyTermSig = ""
        if let web {
            web.navigationDelegate = nil
            web.stopLoading()
            paintedWebs.remove(ObjectIdentifier(web))
            web.configuration.userContentController.removeScriptMessageHandler(forName: "term")
        }
    }
    func claimStandbyTermWeb() -> WKWebView? {
        guard let web = standbyTermWeb else { return nil }
        if standbyTermSig != standbySignature() {
            discardStandbyTermWeb()
            return nil
        }
        guard standbyTermReady, !web.isLoading else { return nil }
        standbyTermWeb = nil
        standbyTermReady = false
        standbyTermSig = ""
        standbyTermClaims += 1
        scheduleStandbyTermWeb(after: 0.4)
        return web
    }
    func makeTermWindow(_ id: Int, only: [String]?) -> NSWindow {
        closingTermWins.remove(id)
        let w = FloorWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 460), styleMask: [.titled, .closable, .miniaturizable, .resizable],
                            backing: .buffered, defer: false)
        w.title = "Terminal"
        w.titleVisibility = .hidden
        w.titlebarAppearsTransparent = true
        w.backgroundColor = dsDynamic(DS.Palette.bgCanvas)  // the page's band takes over once it loads
        w.isReleasedWhenClosed = false
        w.minSize = id == 0 ? centerMinSize : NSSize(width: 300, height: 160)  // the orb's window shares Center's frame (issue 177), so its minimum too
        w.animationBehavior = greenlight.rideTime > 0 ? .default : .none
        w.delegate = self
        let claimed = claimStandbyTermWeb()
        let web = claimed ?? makeTermWeb(frame: .zero)
        w.contentView = web
        let name = id == 0 ? "terminal" : "terminal-\(id)"
        if !w.setFrameUsingName(name) { w.center() }
        w.setFrameAutosaveName(name)
        if id == 0, let saved = lastRestoredSession?.windows.first(where: { $0.id == "term:0" }) {
            let f = restoredWindowFrame(saved.frame.nsRect, minSize: w.minSize, screens: NSScreen.screens.map(\.visibleFrame))
            w.setFrame(f, display: false)
            preZoomFrames[ObjectIdentifier(w)] = f
        } else if id == 0, case let f = sharedFrame(w.frame, min: w.minSize, in: w.screen?.visibleFrame), f != w.frame { w.setFrame(f, display: false) }  // saved under the old 300×160 minimum
        termWins[id] = w
        let fs = FloorState(); floors[id] = fs
        let go: (String) -> Void = { [unowned self, weak web] f in
            if f != "greenlight" { web?.callJS("window.term && term.opens", [f]) } else if id == 0 { goUp(from: web) }
            else if let l = basementOwner(id) { l1Up(l) } else { followUp(web); show(from: termWins[id]) }  // a second Center's: up to it
        }
        floorGo[ObjectIdentifier(w)] = (fs, go)
        floorBar(w, Floors(s: fs, look: greenlight.chromeLook, pick: { [weak web] in web?.callJS("window.pickProjects", [true]) }, go: go))
        if let claimed {
            applyTermWindowColors(claimed, look: termLook())
            bootTerm(wid: id, web: claimed, only: only)
        } else {
            loadTerm(web, only: only)
            maybePreopenFirstPane(wid: id, window: w)
            if standbyTermWeb == nil { scheduleStandbyTermWeb(after: 0.8) }
        }
        return w
    }
    /// A terminal window's own pick: window 0's (the main window's Basement) in termOnly0, a New window's in its termWindows entry. nil: all projects.
    func termOnly(_ wid: Int) -> [String]? {
        livePick(wid == 0 ? ud.array(forKey: "termOnly0") as? [String]
                 : (ud.array(forKey: "termWindows") as? [[String: Any]])?.first { $0["id"] as? Int == wid }?["only"] as? [String], known: nil)
    }
    /// A terminal window's own pick, changed: window 0's in termOnly0, a New window's in its termWindows entry, no other window touched.
    func setTermOnly(_ wid: Int, _ only: [String]?) {
        defer { invalidateScopedSurfaces() }
        if wid == 0 { return ud.set(livePick(only, known: nil), forKey: "termOnly0") }  // nil (all) removes it
        ud.set((ud.array(forKey: "termWindows") as? [[String: Any]] ?? []).map { d in
            guard d["id"] as? Int == wid else { return d }
            var d = d; d["only"] = livePick(only, known: nil); return d  // nil (all) drops the key: UserDefaults can't hold NSNull
        }, forKey: "termWindows")
    }
    /// A new terminal window's id: past every one saved or open.
    func nextTermId(_ saved: [[String: Any]]) -> Int { (saved.compactMap { $0["id"] as? Int } + termWins.keys).max().map { $0 + 1 } ?? 1 }
    /// A termWindows entry: its id, and its projects unless it shows all.
    func termEntry(_ id: Int, _ only: [String]?) -> [String: Any] { var d: [String: Any] = ["id": id]; d["only"] = livePick(only, known: nil); return d }
    /// New window: remembered with its own projects, cascaded off the one you asked from, in front.
    func newTermWindow(_ only: [String]?, from: NSWindow?) {
        var saved = ud.array(forKey: "termWindows") as? [[String: Any]] ?? []
        let nid = nextTermId(saved)
        saved.append(termEntry(nid, only)); ud.set(saved, forKey: "termWindows")  // its projects are its own: no other window follows
        let w = makeTermWindow(nid, only: only)
        if let f = from?.frame { w.setFrameTopLeftPoint(NSPoint(x: f.minX + 30, y: f.maxY - 30)) }
        if let web = w.contentView as? WKWebView { revealOnPaint(w, web) }
        presentWindow(w)
        scheduleSessionSave()
    }
    var pendingTermLaunch = [Int: (path: String, resume: [String: String])]()  // new Terminal windows opened directly on a workspace + session command
    /// Open a brand-new Terminal window in `path` and run the validated agent-session resume command in it.
    func openSessionWindow(path: String, resume: [String: String], only: [String]?, from: NSWindow?) {
        var saved = ud.array(forKey: "termWindows") as? [[String: Any]] ?? []
        let nid = nextTermId(saved)
        saved.append(termEntry(nid, only)); ud.set(saved, forKey: "termWindows")
        try? FileManager.default.removeItem(at: termState(nid))  // never restore an orphaned layout from a prior crash
        pendingTermLaunch[nid] = (path, resume)
        let w = makeTermWindow(nid, only: only)
        if let f = from?.frame { w.setFrameTopLeftPoint(NSPoint(x: f.minX + 30, y: f.maxY - 30)); onScreen(w) }
        if let web = w.contentView as? WKWebView { revealOnPaint(w, web) }
        presentWindow(w)
        scheduleSessionSave()
    }
    /// The windows New window made, as they were at quit.
    func reopenTermWindows() {
        for d in ud.array(forKey: "termWindows") as? [[String: Any]] ?? [] {
            guard let id = d["id"] as? Int, id > 0, d["l1"] == nil else { continue }  // a second Center's Basement: made on its first trip down
            let w = makeTermWindow(id, only: termOnly(id))  // each with its own projects
            if let web = w.contentView as? WKWebView { revealOnPaint(w, web) }
            w.orderFront(nil)
        }
    }
    /// Red button on a window New window made: its shells' tmux sessions go, and so does the window.
    func closeTermWindow(_ wid: Int) {
        guard wid != 0, let w = termWins[wid], let web = w.contentView as? WKWebView else { return }
        closingTermWins.insert(wid)
        invalidateScopedSurfaces()
        web.callJS("window.term && term.closeAll", []) { [weak self] r, _ in
            guard let self else { return }
            for p in r as? [[String: Any]] ?? [] { self.endSession(p, wid: wid) }
            for k in Set(Array(self.ptys.keys) + self.termBridge.paneIds(prefix: "\(wid):")) where k.hasPrefix("\(wid):") { self.stopPty(k); self.ptySession[k] = nil }
            self.dropShare(w)
            self.discardPreopen(wid: wid)
            self.termFeedBatcher.clear(web: web)
            self.termSaveWork.removeValue(forKey: wid)?.cancel()
            self.lastSavedTermStateData.removeValue(forKey: wid)
            self.pendingPalette[wid] = nil
            self.paintedWebs.remove(ObjectIdentifier(web)); self.termWins[wid] = nil; self.closingTermWins.remove(wid); self.paneReplay.forget(wid, open: Set(self.termWins.keys)); self.pendingTermLaunch[wid] = nil; self.pendingFloor[wid] = nil; self.floors[wid] = nil; self.floorGo[ObjectIdentifier(w)] = nil; self.termBadges[wid] = nil
            let n = self.termBadges.values.reduce(0, +); NSApp.dockTile.badgeLabel = n > 0 ? "\(n)" : nil
            ud.set((ud.array(forKey: "termWindows") as? [[String: Any]] ?? []).filter { $0["id"] as? Int != wid }, forKey: "termWindows")
            let url = self.termState(wid)
            self.termSaveQ.sync { try? FileManager.default.removeItem(at: url) }  // behind a write already queued, never before it
            web.configuration.userContentController.removeScriptMessageHandler(forName: "term")  // it holds the app, not the page, but the page would linger
            let oid = ObjectIdentifier(w); self.preZoomFrames[oid] = nil; self.preFullScreen[oid] = nil
            w.setFrameAutosaveName(""); NSWindow.removeFrame(usingName: "terminal-\(wid)"); w.close()  // the next New window may reuse this id
            self.invalidateScopedSurfaces()
            self.scheduleSessionSave()
        }
    }
    /// Your Ghostty look: its config's theme file, then the config's own color/font lines over it (ghostty-web theme keys).
    /// Cached off the main thread in `termMetadata` (including resolved theme file stat) so `loadTerm` / `termTheme` skip disk I/O.
    func ghosttyHome() -> String {
        (uitest ? ud.string(forKey: "ghosttyHome") : nil) ?? NSHomeDirectory()  // --uitest: -ghosttyHome <dir>, never the Mac's own
    }
    func ghosttyLook() -> [String: String] {
        termMetadata.cachedGhosttyLook(home: ghosttyHome())
    }
    /// Refreshes Ghostty config/theme, installed editor app, and ~/.ssh/config hosts off the main thread.
    func warmTermMetadata() {
        let gHome = ghosttyHome()
        termMetadata.refreshGhosttyLookAsync(home: gHome) { [weak self] _ in
            DispatchQueue.main.async {
                guard let self else { return }
                self.termWebs.forEach(self.termTheme)
            }
        }
        termMetadata.refreshEditorAppAsync()
        warmSshHostsAsync()
    }
    var localTmuxOptsSig: String {
        LocalTmux.optsSignature(socket: tmuxSocketName, opts: App.tmuxOpts, hooks: App.paneRecorderHooks(for: "local"))
    }
    /// Resolves local `tmux` once off the main thread, runs `tmux_server.py ensure`, and sets server-global options once per server PID.
    func warmLocalTmux() {
        let p = hostPaths(for: "local")
        let codeDir = (p.code as NSString).expandingTildeInPath
        let ensureScript = codeDir + "/scripts/tmux_server.py"
        let pyBins = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
        let pyBin = pyBins.first(where: { FileManager.default.fileExists(atPath: $0) })
        let homeDir = (p.home as NSString).expandingTildeInPath
        localTmux.warm(socket: tmuxSocketName, opts: App.tmuxOpts, hooks: App.paneRecorderHooks(for: "local"),
                       ensureScript: ensureScript, pyBin: pyBin, greenlightHome: homeDir)
    }
    func rgb(_ c: NSColor) -> String { let c = c.usingColorSpace(.sRGB) ?? c; return String(format: "%02X%02X%02X", Int(c.redComponent * 255), Int(c.greenComponent * 255), Int(c.blueComponent * 255)) }
    /// The terminal page's look: the screen always wears darkTheme with your Ghostty colors and font over it; the chrome follows the mode.
    /// Settings' accent and code font, into a terminal page as it loads and whenever they change (the font: Ghostty's wins, as at load).
    func termTheme(_ web: WKWebView) {
        web.callJS("window.term && term.accent", [accentSet.id])
        web.callJS("window.term && term.font", [termLook()["font"] ?? codeFont])
    }
    func termLook() -> [String: String] {
        var look = ["background": "#" + rgb(darkTheme.bg), "foreground": "#" + rgb(darkTheme.fg), "font": codeFont, "size": "\(Int(fontSize))"]
        look.merge(ghosttyLook()) { _, g in g }  // Ghostty's colors and font win over the app's theme
        return look.merging(termMode) { _, m in m }
    }
    var termMode: [String: String] { ["mode": isDark ? "dark" : "light", "lightBg": "#" + rgb(lightTheme.bg), "lightFg": "#" + rgb(lightTheme.fg)] }
    func applyTermWindowColors(_ web: WKWebView, look: [String: String]) {
        if let b = look["background"], b.count == 7 { web.underPageBackgroundColor = hex(String(b.dropFirst())) }  // the terminal screen's, not white, under a resize (§10.1)
        if let b = isDark ? look["background"] : look["lightBg"], b.count == 7 { web.window?.backgroundColor = hex(String(b.dropFirst())).blended(withFraction: isDark ? 0.22 : 0.05, of: .black) }  // the tab strip's color, so the title band is part of it
    }
    func loadTerm(_ web: WKWebView, only: [String]?, standby: Bool = false) {
        guard let u = page("terminal") else { return }
        var q = URLComponents(url: u, resolvingAgainstBaseURL: false)!
        let look = termLook(), main = !standby && termWins[0]?.contentView === web
        applyTermWindowColors(web, look: look)
        let json = String(data: (try? JSONSerialization.data(withJSONObject: look)) ?? Data(), encoding: .utf8) ?? "{}"
        let side = !standby && (main ? opensBasement : termId(web).flatMap { pendingFloor[$0] } == "basement")  // a second Center's Basement: as l1Down asked
        q.queryItems = [.init(name: "main", value: main ? "1" : "0"), .init(name: "dev", value: devName ?? ""), .init(name: "look", value: json), .init(name: "home", value: host.isEmpty || host == "local" ? NSHomeDirectory() : ""), .init(name: "host", value: host), .init(name: "localname", value: greenlight.localShown), .init(name: "editor", value: editorApp()?.name ?? ""), .init(name: "side", value: side ? "1" : "0"), .init(name: "nativePalette", value: "1"),
                        .init(name: "hosts", value: String(data: (try? JSONSerialization.data(withJSONObject: sshHosts())) ?? Data(), encoding: .utf8))]
        if standby { q.queryItems?.append(.init(name: "standby", value: "1")) }
        if let only { q.queryItems?.append(.init(name: "only", value: String(data: (try? JSONSerialization.data(withJSONObject: only)) ?? Data(), encoding: .utf8))) }
        web.loadFileURL(q.url!, allowingReadAccessTo: u.deletingLastPathComponent())
    }
    /// Whether the orb's window opens on the Basement (the sidebar out) rather than the Pipe; New windows always open on the Pipe.
    var opensBasement: Bool { (wantFloor ?? (greenlight.termOpens == "basement" ? "basement" : "pipe")) == "basement" }
    /// ⌘⇧T: down to the Basement from Greenlight; in the Basement, hides or shows the terminal.
    func toggleTerm() {
        if riding || upstairs { return flipFloors() }
        if termWindow.isVisible && termWindow.isKeyWindow { hideLevel(termWindow); return }
        basement()
    }
    /// Chief's [console: …]: a tmux session (mc-…), a worktree path or the end of one, or a tab's name; terminal.html's term.ws finds the tab.
    /// ponytail: the key window's tabs only; a tab in another Basement window isn't found
    func toConsole(_ w: String) { toWorkspace(w, from: window) }  // the main Center's Chief (a second one's has its own)
    var wantWs: String?, wantResume: [String: String] = [:]  // the worktree a dashboard Basement button asked for, if the terminal page wasn't loaded yet
    /// A puck's `resume` (dash.py add_resume / connectSession) as the page may get it: a harness greenlight knows, a tmux session's name, an agent session ID, and plain absolute binary and login-directory paths, nothing else.
    func resumeOf(_ o: Any?) -> [String: String] {
        let d = o as? [String: Any] ?? [:]
        var out: [String: String] = [:]
        if let h = d["harness"] as? String, ["claude", "codex", "opencode", "gemini", "pi", "agy"].contains(h) { out["harness"] = h }
        if let s = d["session"] as? String, s.range(of: #"^mc-[\w-]{1,64}\z"#, options: .regularExpression) != nil { out["session"] = s }  // as open's; \z: not before a final newline
        if let sid = d["sessionId"] as? String, sid.range(of: #"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\z"#, options: .regularExpression) != nil { out["sessionId"] = sid }
        if let b = d["bin"] as? String, b.range(of: #"^/[\w./@+-]{1,300}\z"#, options: .regularExpression) != nil, !b.contains("..") { out["bin"] = b }
        // the login directory its session is in: one the page can't type resumes nothing (no session, no harness), so a bad login can't start the agent under the default login instead
        if let home = d["home"] as? String {
            if home.range(of: #"^(?:~|/[\w./@+-]{1,300})\z"#, options: .regularExpression) != nil, !home.contains("..") { out["home"] = home } else { out["sessionId"] = nil; out["harness"] = nil }
        }
        return out
    }
    /// The dashboard's Basement buttons: B1 (the sidebar open) on that worktree. resume (a workspace page's button, issue 157):
    /// its last agent's live tmux session, else that agent continuing its last session there; else its latest tab or a new shell.
    /// `l1`: the second Greenlight Center window it was asked from (its Decision Queue, a Basement button, its Chief, its voice stage,
    /// the palette over it): down to its own Basement, as its floor bar (issue 450).
    func toWorkspace(_ path: String, resume: [String: String] = [:], from l1: NSWindow? = nil) {
        if let l = self.l1(of: l1) { return l1Down(l, ws: (path, resume)) }
        let existed = termWins[0] != nil
        wantFloor = "basement"; wantWs = path; wantResume = resume
        let w = termWindow
        if existed || wantWs != nil {
            (w.contentView as? WKWebView)?.callJS("window.term && ((p, r, c) => (term.opens('basement', c), term.ws(p, r), 1))", [path, resume, !w.isVisible]) { [weak self] r, _ in
                if r as? Int == 1 { self?.wantWs = nil; self?.wantResume = [:]; self?.wantFloor = nil }
            }
        }
        down(from: l1)
    }
    /// Down to the Basement. `c`: the Greenlight Center it was asked from (the main `window`, or a second one: down to its own
    /// Basement, as it was), nil when no Center asked (the Basement itself, a banner).
    func down(from c: NSWindow?) {
        if let l = l1(of: c) { return l1Down(l, to: nil, follow: false) }
        upstairs ? ride(up: false) : basement(from: c?.isVisible == true ? c : nil)  // a hidden main Center (its Chief's walk-through, a voice turn) leaves nothing
    }
    /// A plain switch down (⌘⇧T, the orb, the floor bar, the glance, the palette): the Basement shows the tab of the workspace
    /// Center's keys act on (its page or the ring), if it has one there; never a new tab (term.follow). `web`: the Center it leaves.
    func followDown(_ web: WKWebView? = nil, into term: WKWebView? = nil) {  // `term`: the Basement page (default: the main window's)
        guard web != nil || upstairs else { return }  // already down: the Basement keeps its tab
        let term = term ?? termWindow.contentView as? WKWebView
        (web ?? fluid).callJS("window.mc && mc.focus") { r, _ in
            guard let p = (r as? [String: Any])?["path"] as? String, !p.isEmpty else { return }
            term?.callJS("window.term && term.follow", [p])
        }
    }
    /// The floor bar's way down from a Center (`web`; default the main one) to the floor `f` (the Basement or the Pipe):
    /// the Basement shows Center's workspace's tab (followDown); wantFloor holds `f` until the page has it.
    func floorDown(_ f: String, from web: WKWebView? = nil) {
        let existed = termWins[0] != nil
        wantFloor = f
        let w = termWindow
        followDown(web)
        if existed || wantFloor != nil {
            (w.contentView as? WKWebView)?.callJS("window.term && ((v, c) => (term.opens(v, c), 1))", [f, !w.isVisible]) { [weak self] r, _ in
                if r as? Int == 1 { self?.wantFloor = nil }  // the page has it: a later load opens as Settings says
            }
        }
    }
    /// Up from the Basement: Center rings the workspace of the tab you were on (mc.ringPath; a page or a dialog open there stays),
    /// and takes the keys so j/k, b, a and g act on it at once. `web`: the terminal page it leaves (default: the main window's).
    func followUp(_ web: WKWebView? = nil, into center: WKWebView? = nil) {
        let to = center ?? fluid
        (web ?? termWindow.contentView as? WKWebView)?.callJS("window.term && term.focusInfo") { [weak self, weak to] r, _ in
            guard let self, let to, let p = (r as? [String: Any])?["path"] as? String, !p.isEmpty else { return }
            to.callJS("window.mc && mc.ringPath", [p]) { [weak self, weak to] r, _ in
                guard let self, let to, r as? Bool == true else { return }
                if let w = to.window, w.isVisible, to !== fluid || upstairs { w.makeFirstResponder(to) }
                else if to === fluid && headedUp { keysOnShow = true }  // the ride may still be on: show() hands them over
            }
        }
    }
    var keysOnShow = false
    /// A Basement ping's banner, clicked: the window it came from, on the pane that pinged, or its workspace's latest tab if
    /// that pane has closed since. A window closed since: Center, as any other banner.
    func toPane(wid: Int, windowNumber: Int, pane: Int, ws: String, session: String) {
        guard let w = termWins[wid], w.windowNumber == windowNumber, let web = w.contentView as? WKWebView else { return show() }
        web.callJS("window.term && ((id, ws, session) => term.showPane(id, ws, session) || term.follow(ws))", [pane, ws, session])
        if let l = basementOwner(wid) { return l1Down(l, to: nil, follow: false) }  // a second Center's Basement: in that Center's place
        if wid != 0 { return presentWindow(w) }
        down(from: nil)
    }
    /// The Basement in front. `from`: the window it replaces (default: Center when it's up), whose frame it takes.
    func basement(from: NSWindow? = nil) {
        // a trip from the main Center: when it's up, or when it asked though it was hidden (its Chief's walk-through, a voice turn)
        let leaving = from === window || from == nil && upstairs
        let center = leaving && window.isVisible ? window : nil
        hand(termWindow, from: leaving ? center : from)
        if let center { stepAside(center); hideFloaters() }  // as show() steps the Basement aside: one floor in front (a ride has already)
        wantTrees(.visit)  // the sidebar as Center has it: a live stream's is; else a fetch (dash.py trees), the last list until then
        upstairs = false
        if let web = termWindow.contentView as? WKWebView { revealOnPaint(termWindow, web) }
        presentWindow(termWindow)
        if !uitest { (termWindow.contentView as? WKWebView)?.callJS("window.term && term.focus", []) }
        syncOrbs()
        scheduleSessionSave()
    }
    /// A 2–4 word tab name from a tab's recent output: headless LLM call on this Mac (Settings → Terminal's model & effort); "" when it fails.
    func aiTabName(_ text: String, done: @escaping (String) -> Void) {
        desktopAnswer("Name this terminal tab in 2 to 4 words, from what is going on in it (the project, task or tool). "
            + "Reply with only the name: no quotes, no punctuation at the end.\n\n" + String(text.suffix(6000)), chain: greenlight.helperChain(.tabName)) { out in
            done(String(String(out.split(separator: "\n").first ?? "").trimmingCharacters(in: CharacterSet(charactersIn: "\"'`*. ").union(.whitespaces)).prefix(40)))
        }
    }
    /// Headless LLM call (Claude, Codex, or agy) with quota fallback: its stdout reply, "" when all fail.
    func desktopAnswer(_ prompt: String, chain: [ModelFallback], done: @escaping (String) -> Void) {
        func attempt(_ idx: Int) {
            guard idx < chain.count else { done(""); return }
            let pick = chain[idx]
            let inv = llmInvocation(prompt, model: pick.model, effort: pick.effort)
            let id = routeModel(pick.model).id ?? (inv.harness == "claude" ? "claude-haiku-5-5" : nil)
            if greenlight.isLocallyCapped(inv.harness, model: id) { attempt(idx + 1); return }
            let finish: (String) -> String = { toollessReply(inv.harness, $0) }
            let handle: (Int32, String, String, Bool) -> Void = { [weak self] code, rawOut, rawErr, missing in
                let text = code == 0 ? finish(rawOut) : ""
                if !text.isEmpty {
                    done(text)
                    return
                }
                // a tool-free run that took a tool step: its text is the model's, never a quota or sign-in error
                if code == 0 && toollessExitTookTool(inv.harness, rawOut) { done(""); return }
                let combined = toollessFailureText(inv.harness, out: rawOut, err: rawErr)
                let limited = isLimitErrorText(combined)
                if limited {
                    let scoped = combined.range(of: #"\bon this model\b|\bmodel_capacity_exhausted\b|\bcapacity exhausted\b"#,
                                                options: [.regularExpression, .caseInsensitive]) != nil
                    self?.greenlight.recordLocalLimit(inv.harness, model: scoped ? id : nil)
                }
                if missing || limited || isAuthErrorText(combined) { attempt(idx + 1) } else { done("") }
            }
            if !devSsh(host).isEmpty {  // a dev copy asks the host's CLI: one here would connect in the copy's name
                askHostCLI(inv.shell, stdin: inv.stdin, on: host) { handle($0, $1, $2, $0 == 127) }
                return
            }
            DispatchQueue.global().async {
                let p = Process(), inPipe = Pipe(), out = Pipe(), err = Pipe()
                p.executableURL = URL(fileURLWithPath: inv.bin)
                p.arguments = inv.args
                // a private, empty directory per run (harness.restricted_workspace): agy's workspace is its cwd
                let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-llm-\(UUID().uuidString)")
                let made = (try? FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: false,
                                                                    attributes: [.posixPermissions: 0o700])) != nil
                defer { if made { try? FileManager.default.removeItem(at: scratch) } }
                p.currentDirectoryURL = made ? scratch : FileManager.default.temporaryDirectory  // never a "missing CLI" for a failed mkdir
                var env = ProcessInfo.processInfo.environment
                env["PATH"] = "\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:/usr/local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
                p.environment = env
                p.standardInput = inPipe; p.standardOutput = out; p.standardError = err
                final class DataBuf { var d = Data() }
                let ioQ = DispatchQueue(label: "greenlight.claudep.io")
                let outBuf = DataBuf(), errBuf = DataBuf()
                let outReader = PipeReader(out.fileHandleForReading, on: ioQ) { outBuf.d.append($0) }
                let errReader = PipeReader(err.fileHandleForReading, on: ioQ) { errBuf.d.append($0) }
                var rawOut = "", rawErr = "", rc: Int32 = -1, missing = false
                if (try? p.run()) != nil {
                    DispatchQueue.global(qos: .userInitiated).async {
                        try? inPipe.fileHandleForWriting.write(contentsOf: Data(inv.stdin.utf8))
                        try? inPipe.fileHandleForWriting.close()
                    }
                    p.waitUntilExit()
                    let deadline = DispatchTime.now() + 0.5
                    outReader.finish(until: deadline)
                    errReader.finish(until: deadline)
                    rc = p.terminationStatus
                    rawOut = String(decoding: outBuf.d, as: UTF8.self)
                    rawErr = String(decoding: errBuf.d, as: UTF8.self)
                } else {
                    outReader.cancel()
                    errReader.cancel()
                    missing = true
                }
                let finalRc = rc, finalOut = rawOut, finalErr = rawErr, finalMissing = missing
                DispatchQueue.main.async { handle(finalRc, finalOut, finalErr, finalMissing) }
            }
        }
        attempt(0)
    }
    /// Each pane is a tmux session on its own socket, so quitting the app only detaches: relaunch reattaches, and
    /// after a reboot `new-session -A` starts it fresh in the workspace. Options go inline: no config on either host.
    static let tmuxOpts = ["set -g status off", "set -g prefix None", "set -s escape-time 0", "set -g set-titles on",
        // the inner app's own title (Claude Code's "✳ name"); else the folder, not tmux's default (the hostname); "⌬ " for codex, "◈ " for agy
        "set -g set-titles-string '#{?#{m:*codex*,#{pane_current_command}},⌬ ,#{?#{m:*agy*,#{pane_current_command}},◈ ,}}#{?#{==:#{pane_title},#{host}},#{pane_current_path},#{pane_title}}'",
        "set -g default-terminal tmux-256color", "set -s 'terminal-features[90]' 'xterm-256color:RGB'", "set -g allow-passthrough on",
        "set -g history-limit 50000", "set -s 'terminal-overrides[90]' '*:smcup@:rmcup@'",  // no alternate screen: slow output also lands in the page's own scrollback
        // tmux draws screens, not lines: a fast burst reaches the page as its last screenful, so the history is tmux's. The page's
        // wheel sends SGR wheel events (after paneCmd's tmuxMark): copy-mode (-e: out again at the bottom), a line each; ⌃⌥⇧-wheel
        // down leaves copy-mode before a keystroke, ⌃⌥⇧-wheel up is ⌘K's clear-history. The page sends no clicks, so they stay its own; drags below.
        // A selection being dragged or kept stops the wheel a line short of the bottom, where -e would leave copy-mode and drop it.
        "set -g mouse on", "bind -T copy-mode WheelUpPane send -X scroll-up", "bind -T copy-mode-vi WheelUpPane send -X scroll-up",
        "bind -T copy-mode WheelDownPane if -F '#{&&:#{selection_present},#{e|<=:#{scroll_position},1}}' '' 'send -X scroll-down'",
        "bind -T copy-mode-vi WheelDownPane if -F '#{&&:#{selection_present},#{e|<=:#{scroll_position},1}}' '' 'send -X scroll-down'",
        // ⌃⌥⇧ in the root table: copy-mode falls back to it, and an app that asked for the mouse never sees them
        "bind -n C-M-S-WheelDownPane if -F '#{pane_in_mode}' 'send -X cancel'", "bind -n C-M-S-WheelUpPane clear-history",
        // the page's drags (terminal.html tmuxDrag): copy-mode selects in tmux's history, so output can't move it, the wheel extends it
        // and the top and bottom rows scroll; the drag's end copies (OSC 52 to the page) and keeps the selection, stopped so the wheel
        // can't move its end, till the page leaves copy-mode (HIST_EXIT: a click, a key, another pane or tab); ade_basement.send
        // cancels copy-mode before its keys. An app that asked for the mouse gets no clicks or drags, as before;
        // the selection is drawn as ghostty-web draws its own, the screen's colours swapped.
        // -H: the drag's copy-mode draws no position badge ([0/N]), even once the wheel or an edge row scrolls it into the history;
        // a wheel up that starts its own copy-mode still shows it.
        "bind -n MouseDown1Pane select-pane -t =", "bind -n MouseDrag1Pane if -F '#{pane_in_mode}' 'send -M' 'copy-mode -MH'",
        "bind -T copy-mode MouseDragEnd1Pane 'send -X copy-pipe-no-clear; send -X stop-selection'",
        "bind -T copy-mode-vi MouseDragEnd1Pane 'send -X copy-pipe-no-clear; send -X stop-selection'",
        "set -g mode-style 'fg=default,bg=default,reverse'",
        // a pane keeps copy-mode across a detach (quit, reload): a reattach leaves it, as the new page doesn't know to
        "set-hook -g client-attached 'if -F \"#{pane_in_mode}\" \"send -X cancel\"'",
        // the alternate screen (less, man) without the mouse gets arrow keys, as Ghostty's alternate scroll; an app that asked for the mouse, its events
        "bind -n WheelUpPane if -F '#{||:#{pane_in_mode},#{mouse_any_flag}}' 'send -M' 'if -F \"#{alternate_on}\" \"send Up\" \"copy-mode -e\"'",
        "bind -n WheelDownPane if -F '#{||:#{pane_in_mode},#{mouse_any_flag}}' 'send -M' 'if -F \"#{alternate_on}\" \"send Down\"'"]
    // ponytail: the two lists are set at a fixed index, as an append (-as) grew them on every attach
    static var tmux: String { "tmux -L \(shellQuote(tmuxSocketName)) -f /dev/null" }
    /// A new shell beside a pane (⌘T, ⌘D) starts in that pane's live folder: tmux's pane_current_path for its session on this
    /// host. No such session here (another host, no tmux, no server) or a folder that's gone: it stays in the workspace's.
    static func inheritCd(from: String) -> String {
        guard isValidSessionName(from) else { return "" }
        return "d=$(\(tmux) display-message -p -t \(shellQuote("=" + from + ":")) '#{pane_current_path}' 2>/dev/null && printf x) && d=${d%x} && d=${d%?} && [ -n \"$d\" ] && cd \"$d\" 2>/dev/null; "
    }
    /// Escape a string as a tmux double-quoted argument (`\`, `"`, and `$`).
    static func tmuxQuote(_ s: String) -> String {
        "\"" + s
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
            .replacingOccurrences(of: "$", with: "\\$") + "\""
    }
    /// Escape literal `#` as `##` for tmux commands that run status-left format expansion (`pipe-pane`).
    static func tmuxFormatEscape(_ s: String) -> String {
        s.replacingOccurrences(of: "#", with: "##")
    }
    /// Idempotent tmux hooks (`after-new-session[1]`, `client-attached[1]`) that attach `pane_log.py record`
    /// via `pipe-pane -O` when `#{pane_pipe}` is 0. Safe on remote hosts: no-ops cleanly if `pane_log.py` is absent.
    static func paneRecorderHooks() -> [String] { paneRecorderHooks(for: host) }
    static func paneRecorderHooks(for targetHost: String) -> [String] {
        let p = hostPaths(for: targetHost)
        let script = tmuxFormatEscape("\(shellPath(p.code))/scripts/pane_log.py")
        let home = tmuxFormatEscape(shellPath(p.home))
        let sock = tmuxFormatEscape(shellQuote(tmuxSocketName))
        let pipeShell = "[ -f \(script) ] && GREENLIGHT_HOME=\(home) exec python3 \(script) record --pane #{pane_id} --socket \(sock)"
        let innerPipe = "pipe-pane -O " + tmuxQuote(pipeShell)
        let hookVal = "if -F \"#{||:#{pane_pipe},#{m:gl-warm-*,#{session_name}}}\" \"\" " + tmuxQuote(innerPipe)
        return [
            "set-hook -g 'after-new-session[1]' \(shellQuote(hookVal))",
            "set-hook -g 'client-attached[1]' \(shellQuote(hookVal))"
        ]
    }
    /// What a pane prints just before it runs tmux: the page sends tmux's wheel events (terminal.html `wheel()`) only after it.
    static let tmuxMark = "\\033]6973;greenlight-tmux\\007"
    /// The pane's command: tmux (or a plain login shell where there's none) in the workspace, here or on GREENLIGHT_HOST over ssh.
    /// `run`: a command too long to type (terminal.html `newPane`). One interactive login shell evals it, then becomes a login shell:
    /// `trap : INT` keeps a ^C (or a stray quote) from ending the pane, and nothing is left to hand the terminal back to. It's in the
    /// command once, as `r`. tmux gets it through a temp file in $TMPDIR (BSD `mktemp -t` ignores it), as it refuses a command over 16 KB; a live session (a reconnect that
    /// raced the mark) ignores it, so none then (`/dev/null/live`: never a file). `command`: the rc's aliases are loaded. No tmux, or no file (`>|`: noclobber), and this shell runs it. `runMark` tells the
    /// page it's handled, so a reconnect doesn't send it again. Known gap: zsh sets the trap after its rc files, so a ^C while
    /// `.zshrc` loads ends the pane (click the move again); so does a drop in the instant between the mark and tmux's session.
    static let runMark = "\\033]6973;greenlight-run\\007"
    /// Fast PATH prefix so `/bin/sh -c` finds `tmux` and `python3` without spawning an outer login shell (`$SHELL -lc`).
    static let fastPathPrefix = #"PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/opt/local/bin:/nix/var/nix/profiles/default/bin:$HOME/.nix-profile/bin:$PATH"; export PATH; "#
    /// Printed just before tmux when the session didn't already exist (first open or post-reboot): lets Basement offer OSC 7577 resume.
    static let freshMark = "\\033]6973;greenlight-fresh\\007"
    func paneCmd(session: String, cwd: String, on host: String, run: String = "", from: String = "", hooksHost: String? = nil) -> String {
        let envArgs = "GREENLIGHT_SESSION=\(shellQuote(session)) GREENLIGHT_TMUX_SOCKET=\(shellQuote(tmuxSocketName))"
        let go = { (arg: String) in "exec $SHELL -lic " + shellQuote("trap : INT; eval \"\(arg)\"; exec $SHELL -l") + " greenlight " }
        let goNoTmux = { (arg: String) in "exec env \(envArgs) $SHELL -lic " + shellQuote("trap : INT; eval \"\(arg)\"; exec $SHELL -l") + " greenlight " }
        let inner = App.fastPathPrefix + (cwd.isEmpty ? "cd; " : "cd \(shellQuote(cwd)) 2>/dev/null || cd; ")
            // a Mac's server starts from launchd, outside this app's coalition (a Force Quit kills the coalition): tmux_server.py.
            // rc 3: a server holds the socket but doesn't answer, and start-server would put a second one on it, orphaning every
            // agent: a plain shell instead, before any mark (the page mustn't take it for tmux) or the run (never marked delivered)
            + (isLocalHost(hooksHost ?? host) ? "\(pyCmd(on: "local"))/tmux_server.py ensure >/dev/null 2>&1 || [ $? != 3 ] || { "
                + "echo 'greenlight: the tmux server is not answering (out of open files?), so no second one was started: see diag.py doctor'; "
                + "exec env \(envArgs) $SHELL -l; }; " : "")
            + (run.isEmpty ? "command -v tmux >/dev/null || exec env \(envArgs) $SHELL -l; "
                : "r=\(shellQuote(run)); f=; if ! command -v tmux >/dev/null; then :; "
                + "elif \(App.tmux) has-session -t \(shellQuote("=" + session)) 2>/dev/null; then f=/dev/null/live; "
                + "elif f=$(mktemp \"${TMPDIR:-/tmp}/greenlight-run.XXXXXX\") && printf %s \"$r\" >| \"$f\"; then :; else [ -z \"$f\" ] || rm -f \"$f\"; f=; fi; "
                + "printf '\(App.runMark)'; [ -n \"$f\" ] || \(goNoTmux("$1"))\"$r\"; ")
            + App.inheritCd(from: from)  // past ensure's guard: a server that doesn't answer never gets asked
            + "unset TMUX; printf '\(App.tmuxMark)'; "  // unset TMUX: a launch from inside tmux would refuse to nest; -A attaches a live session read-write
            + "\(App.tmux) has-session -t \(shellQuote("=" + session)) 2>/dev/null || printf '\(App.freshMark)'; "
            // a server started here inherits this shell's open-file limit (a Mac app's is 256): tmux_server.NOFILE, never lowered
            + "[ \"$(ulimit -n)\" -lt 8192 ] 2>/dev/null && ulimit -Sn 8192 2>/dev/null; "
            // tmux passes a shell command, so paths inserted inside its single quotes need their own escaping. A folder
            // with a quote can also put one in $f (the long-run file under $TMPDIR).
            + #"q=$(printf %s "$PWD" | sed "s/'/'\\\\''/g" && printf x); q=${q%x}; h=$(printf %s "$f" | sed "s/'/'\\\\''/g" && printf x); h=${h%x}; "#
            + "exec \(App.tmux) start-server \\; "
            + (App.tmuxOpts + App.paneRecorderHooks(for: hooksHost ?? host)).joined(separator: " \\; ")
            + " \\; new-session -A -s \(shellQuote(session)) -c \"$PWD\" -e \(shellQuote("GREENLIGHT_SESSION=" + session)) -e \(shellQuote("GREENLIGHT_TMUX_SOCKET=" + tmuxSocketName))"
            // the pane cds itself, as `-c` is skipped once the server's own cwd is gone (term_bridge._in_dir); -A onto a live session: tmux ignores it
            + " " + shellQuote("cd '") + "\"$q\"" + shellQuote("' 2>/dev/null || cd; ")
            + (run.isEmpty ? shellQuote("exec $SHELL -l") : shellQuote(go("$(command cat \"$1\" 2>/dev/null && command rm -f \"$1\")") + "'") + "\"$h\"" + shellQuote("'"))
        if host.isEmpty || host == "local" { return inner }
        return "exec ssh -qt -o ControlMaster=no -o ControlPath=none -o ServerAliveInterval=15 \((devSsh(host) + ["--", host]).map(shellQuote).joined(separator: " ")) \(shellQuote("exec sh -c " + shellQuote(inner)))"
    }
    /// Direct binary + argv for `Pty.start(exe:args:)`: skips both local and remote outer login shells,
    /// and routes remote panes over `muxSocket` when `SshMux` has a warm ControlMaster ready.
    func paneLaunch(session: String, cwd: String, on host: String, run: String = "", from: String = "", muxSocket: String? = nil) -> (exe: String, args: [String]) {
        let inner = paneCmd(session: session, cwd: cwd, on: "local", run: run, from: from, hooksHost: host)
        if host.isEmpty || host == "local" { return ("/bin/sh", ["-c", inner]) }
        let remote = "exec sh -c " + shellQuote(inner)
        if let muxSocket { return (sshBin, SshMux.slaveArgs(host: host, sockPath: muxSocket, devArgs: devSsh(host), remoteCmd: remote)) }
        return (sshBin, SshMux.directArgs(host: host, devArgs: devSsh(host), remoteCmd: remote))
    }
    /// Pre-forks the first restored local pane's PTY while a cold WKWebView loads (Tier 3),
    /// buffering output until `openPane` adopts it. Skipped when `termBridge` is already ready on local
    /// or when the target is remote (which relies on `termBridge` / `SshMux` watchdogs).
    func maybePreopenFirstPane(wid: Int, window: NSWindow) {
        guard !unittest, pendingTermLaunch[wid] == nil, wid != 0 || wantWs == nil else { return }
        guard let target = PreopenedPane.firstSavedPane(from: termStateOnDisk(wid)),
              let at = paneTarget(target.ws),
              isLocalHost(at.host),
              !termBridge.isReady(on: at.host) else { return }
        discardPreopen(wid: wid)
        let sideOffset: CGFloat = (wid == 0 ? opensBasement : pendingFloor[wid] == "basement") ? 280 : 0
        let cols = max(40, min(240, Int(max(320, window.frame.width - sideOffset - 16) / 9)))
        let rows = max(12, min(100, Int(max(200, window.frame.height - 64) / 18)))
        let directBin = localTmux.fastPathBinary(socket: tmuxSocketName, optsSig: localTmuxOptsSig)
        let exe: String
        let args: [String]
        let cwd: String?
        if let directBin {
            let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
            exe = directBin
            args = LocalTmux.directSessionArgs(socket: tmuxSocketName, session: target.session, cwd: at.cwd, shell: shell)
            cwd = at.cwd.isEmpty ? NSHomeDirectory() : at.cwd
        } else {
            let launch = paneLaunch(session: target.session, cwd: at.cwd, on: at.host)
            exe = launch.exe; args = launch.args; cwd = nil
        }
        let p = Pty()
        let gate = directBin != nil ? DirectTmuxGate() : nil
        let pre = PreopenedPane(wid: wid, host: at.host, session: target.session, ws: target.ws, cols: cols, rows: rows,
                                directGate: gate, pty: p)
        p.onOutputBase64 = { [weak self, weak pre] b64 in
            guard let self, let pre, self.preopenedPanes[wid] === pre else { return }
            let emittedMark: Bool
            let chunks: [String]
            if let gate = pre.directGate {
                let wasAttached = gate.attached
                guard let ready = gate.accept(b64) else { return }
                emittedMark = !wasAttached
                chunks = ready
            } else {
                emittedMark = false
                chunks = [b64]
            }
            for (idx, chunk) in chunks.enumerated() {
                if !pre.appendChunk(chunk, realOutput: !(emittedMark && idx == 0)) {
                    self.discardPreopen(wid: wid)
                    return
                }
            }
        }
        p.onExit = { [weak self, weak pre] code in
            guard let self, let pre, self.preopenedPanes[wid] === pre else { return }
            pre.exitedCode = code
            if let gate = pre.directGate, !gate.attached, code != 0 {
                self.localTmux.invalidateServer()
                self.warmLocalTmux()
            }
            self.discardPreopen(wid: wid)
        }
        let exp = DispatchWorkItem { [weak self, weak pre] in
            guard let self, let pre, self.preopenedPanes[wid] === pre else { return }
            self.discardPreopen(wid: wid)
        }
        pre.expiry = exp
        preopenedPanes[wid] = pre
        DispatchQueue.main.asyncAfter(deadline: .now() + PreopenedPane.lifetime, execute: exp)
        p.start(cols: cols, rows: rows, exe: exe, args: args, cwd: cwd)
    }
    func discardPreopen(wid: Int) {
        preopenedPanes.removeValue(forKey: wid)?.cancelAndStop()
    }
    func discardAllPreopens() {
        for wid in Array(preopenedPanes.keys) { discardPreopen(wid: wid) }
    }
    static let muxFirstByteTimeout: TimeInterval = 1.5
    func openPane(wid: Int, tid: Int, session: String, ws: String, cols: Int, rows: Int, run: String, from: String = "", web: WKWebView?, allowMux: Bool = true, allowBridge: Bool = true, allowDirectTmux: Bool = true, checkFresh: Bool = false, keepPendingIn: Bool = false, why: String? = nil) {
        Diag.enter("openPane"); defer { Diag.leave() }
        guard let at = paneTarget(ws) else { return }
        let id = "\(wid):\(tid)"
        stopPty(id, keepPendingIn: keepPendingIn)
        ptyWs[id] = ws
        let isRemote = !isLocalHost(at.host)
        if run.isEmpty && from.isEmpty && !checkFresh,
           let pre = preopenedPanes[wid], pre.host == at.host, pre.session == session, pre.ws == ws,
           pre.exitedCode == nil, !pre.overflowed {
            preopenedPanes.removeValue(forKey: wid)
            pre.expiry?.cancel(); pre.expiry = nil
            let p = pre.pty
            let gate = pre.directGate
            var gotOutput = pre.gotRealOutput
            let t0 = Date()
            p.onOutputBase64 = { [weak self, weak web, weak p] b64 in
                guard let self, let p, self.ptys[id] === p else { return }
                let chunks: [String]
                if let gate {
                    guard let ready = gate.accept(b64) else { return }
                    chunks = ready
                } else {
                    chunks = [b64]
                }
                if !gotOutput {
                    gotOutput = true
                    self.ptyPendingIn[id] = nil
                    Diag.event("pane_open", ["secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                             "name": "preopen", "host_kind": "local", "fallback": false, "why": "preopen"])
                }
                if let web {
                    for chunk in chunks { self.termFeedBatcher.enqueue(web: web, tid: tid, b64: chunk) }
                }
            }
            p.onExit = { [weak self, weak web, weak p] code in
                guard let self, let p, self.ptys[id] === p else { return }
                if let gate, !gate.attached, code != 0 {
                    self.localTmux.invalidateServer()
                    self.warmLocalTmux()
                    let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                    self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: allowMux, allowBridge: false, allowDirectTmux: false, checkFresh: checkFresh, keepPendingIn: true, why: "direct_tmux_fallback")
                    return
                }
                if let web { self.termFeedBatcher.flush(web: web) }
                self.ptys[id] = nil; self.ptyCleanup[id] = nil; self.ptySize[id] = nil; self.ptyPendingIn[id] = nil
                web?.callJS("window.term && term.exited", [tid, Int(code)])
            }
            ptySize[id] = (cols, rows)
            ptys[id] = p; ptySession[id] = session
            if let gate, !gate.attached { ptyPendingIn[id] = ptyPendingIn[id] ?? [] } else { ptyPendingIn[id] = nil }
            if pre.cols != cols || pre.rows != rows { p.resize(cols: cols, rows: rows) }
            if let web {
                for chunk in pre.chunks { termFeedBatcher.enqueue(web: web, tid: tid, b64: chunk) }
            }
            if pre.gotRealOutput {
                Diag.event("pane_open", ["secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                         "name": "preopen", "host_kind": "local", "fallback": false, "why": "preopen"])
            }
            if allowBridge && runsScripts(ws) { termBridge.warm(host: at.host, cwd: at.cwd, from: from) }
            return
        }
        // pane_open's `why`: a re-entry's own reason, else the bridge's state now (before warm/open start one)
        let skip = why ?? (runsScripts(ws) ? termBridge.skipReason(on: at.host) : "no_scripts")
        if allowBridge && runsScripts(ws) && termBridge.isReady(on: at.host) {
            let t0 = Date()
            var gotOpened = false, gotPrompt = false, fellBack = false, warmHit = false
            var watchdog: DispatchWorkItem?
            let cancelWd: () -> Void = { watchdog?.cancel(); watchdog = nil }
            let hooks = TermBridgePool.PaneHooks(
                onOpened: { warm in
                    warmHit = warm; gotOpened = true
                    cancelWd()  // bridge answered: never kill the shared host bridge for a slow shell startup
                },
                onOutput: { [weak self, weak web] b64, isMark in
                    if !isMark && !gotPrompt {
                        gotPrompt = true
                        cancelWd()
                        self?.ptyPendingIn[id] = nil
                        Diag.event("pane_open", ["secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                                 "name": warmHit ? "bridge_warm" : "bridge",
                                                 "host_kind": isRemote ? "remote" : "local", "fallback": false, "why": "bridge"])
                    }
                    if let web { self?.termFeedBatcher.enqueue(web: web, tid: tid, b64: b64) }
                },
                onExit: { [weak self, weak web] code in
                    cancelWd()
                    guard let self, !fellBack else { return }
                    if let web { self.termFeedBatcher.flush(web: web) }
                    let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                    self.ptyCleanup[id] = nil; self.ptySize[id] = nil
                    if !gotPrompt && code != 0 {
                        self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: allowMux, allowBridge: false, allowDirectTmux: allowDirectTmux, checkFresh: checkFresh, keepPendingIn: true, why: "exit_before_prompt")
                        return
                    }
                    self.ptyPendingIn[id] = nil
                    web?.callJS("window.term && term.exited", [tid, Int(code)])
                }
            )
            hooks.inputRejected = { [weak self, weak web] in
                self?.toastTerm(web, "Terminal busy. Input was not sent. Try again when the program resumes.")
            }
            if termBridge.open(id: id, host: at.host, session: session, cwd: at.cwd, cols: cols, rows: rows, run: run, from: from, hooks: hooks) {
                let wd = DispatchWorkItem { [weak self, weak web] in
                    guard let self, !gotOpened, !gotPrompt, self.termBridge.hasPane(id) else { return }
                    fellBack = true
                    cancelWd()
                    let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                    if self.termBridge.activePaneCount(on: at.host) > 1 {
                        // Other healthy tabs share this bridge: only fall back this pane without tearing down the host bridge.
                        self.termBridge.close(id: id)
                        self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: allowMux, allowBridge: false, allowDirectTmux: allowDirectTmux, checkFresh: checkFresh, keepPendingIn: true, why: "wd_fallback")
                    } else {
                        self.termBridge.fail(host: at.host, exceptPane: id)
                        self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: false, allowBridge: false, allowDirectTmux: allowDirectTmux, checkFresh: checkFresh, keepPendingIn: true, why: "wd_fail")
                    }
                }
                watchdog = wd
                DispatchQueue.main.asyncAfter(deadline: .now() + App.muxFirstByteTimeout, execute: wd)
                ptyCleanup[id] = cancelWd
                ptySize[id] = (cols, rows)
                ptyPendingIn[id] = ptyPendingIn[id] ?? []
                ptySession[id] = session
                return
            }
        }
        if allowBridge && runsScripts(ws) { termBridge.warm(host: at.host, cwd: at.cwd, from: from) }
        let directBin = (allowDirectTmux && !isRemote && run.isEmpty && from.isEmpty && !checkFresh)
            ? localTmux.fastPathBinary(socket: tmuxSocketName, optsSig: localTmuxOptsSig)
            : nil
        if !isRemote && directBin == nil && !localTmux.isDeaf { warmLocalTmux() }
        let muxSlot = (allowMux && isRemote) ? sshMux.acquire(host: at.host) : nil
        let exe: String
        let args: [String]
        let launchCwd: String?
        let via: String
        if let directBin {
            let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
            exe = directBin
            args = LocalTmux.directSessionArgs(socket: tmuxSocketName, session: session, cwd: at.cwd, shell: shell)
            launchCwd = at.cwd.isEmpty ? NSHomeDirectory() : at.cwd
            via = "local_tmux"
        } else {
            let launch = paneLaunch(session: session, cwd: at.cwd, on: at.host, run: run, from: from, muxSocket: muxSlot?.sockPath)
            exe = launch.exe; args = launch.args; launchCwd = nil
            via = muxSlot != nil ? "mux" : (isRemote ? "direct" : "local")
        }
        let fallback = (isRemote && !allowMux) || (!isRemote && !allowDirectTmux)
        let p = Pty()
        let t0 = Date()
        let gate = directBin != nil ? DirectTmuxGate() : nil
        var gotOutput = false, fellBack = false, released = false
        var watchdog: DispatchWorkItem?
        let releaseSlot: () -> Void = { [weak self] in
            guard !released else { return }
            released = true
            watchdog?.cancel(); watchdog = nil
            if let muxSlot { self?.sshMux.release(muxSlot) }
        }
        p.onOutputBase64 = { [weak self, weak web, weak p] b64 in
            guard let self, let p, self.ptys[id] === p else { return }
            let chunks: [String]
            if let gate {
                guard let ready = gate.accept(b64) else { return }
                chunks = ready
            } else {
                chunks = [b64]
            }
            if !gotOutput {
                gotOutput = true
                watchdog?.cancel(); watchdog = nil
                self.ptyPendingIn[id] = nil
                if !isRemote && directBin == nil && self.localTmux.isDeaf == false {
                    self.warmLocalTmux()
                }
                Diag.event("pane_open", ["secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                         "name": via, "host_kind": isRemote ? "remote" : "local", "fallback": fallback, "why": skip])
            }
            if let web {
                for chunk in chunks { self.termFeedBatcher.enqueue(web: web, tid: tid, b64: chunk) }
            }
        }
        p.onExit = { [weak self, weak web, weak p] code in
            releaseSlot()
            guard let self, !fellBack, let p, self.ptys[id] === p else { return }
            if let gate, !gate.attached, code != 0 {
                // Direct `tmux -N` failed before terminal init (server died or deaf): discard stderr and fall back cleanly.
                self.localTmux.invalidateServer()
                self.warmLocalTmux()
                let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: allowMux, allowBridge: false, allowDirectTmux: false, checkFresh: checkFresh, keepPendingIn: true, why: "direct_tmux_fallback")
                return
            }
            if let web { self.termFeedBatcher.flush(web: web) }
            if let muxSlot, !gotOutput, code != 0 {
                self.sshMux.fail(muxSlot)
                let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: false, allowBridge: false, allowDirectTmux: allowDirectTmux, checkFresh: checkFresh, keepPendingIn: true, why: skip)
                return
            }
            self.ptys[id] = nil; self.ptyCleanup[id] = nil; self.ptySize[id] = nil; self.ptyPendingIn[id] = nil
            web?.callJS("window.term && term.exited", [tid, Int(code)])
        }
        if let muxSlot {
            let wd = DispatchWorkItem { [weak self, weak web, weak p] in
                guard let self, !gotOutput, let p, self.ptys[id] === p else { return }
                fellBack = true
                releaseSlot()
                self.sshMux.fail(muxSlot)
                let sz = self.ptySize[id] ?? (cols: cols, rows: rows)
                self.openPane(wid: wid, tid: tid, session: session, ws: ws, cols: sz.cols, rows: sz.rows, run: run, from: from, web: web, allowMux: false, allowBridge: false, allowDirectTmux: allowDirectTmux, checkFresh: checkFresh, keepPendingIn: true, why: skip)
            }
            watchdog = wd
            DispatchQueue.main.asyncAfter(deadline: .now() + App.muxFirstByteTimeout, execute: wd)
        }
        ptyCleanup[id] = releaseSlot
        ptySize[id] = (cols, rows)
        if muxSlot != nil || directBin != nil { ptyPendingIn[id] = ptyPendingIn[id] ?? [] }
        ptys[id] = p; ptySession[id] = session
        p.start(cols: cols, rows: rows, exe: exe, args: args, cwd: launchCwd)
        if keepPendingIn, let queued = ptyPendingIn[id], !queued.isEmpty {
            for chunk in queued { p.write(chunk) }
        }
        if muxSlot == nil && directBin == nil { ptyPendingIn[id] = nil }
    }
    var netMonitor: NWPathMonitor?, wakeObs: NSObjectProtocol?, wakeWork: DispatchWorkItem?, wasNetDown = false, lastNetIfaces: [String]?
    var historyProcs = [String: Process]()
    /// Reconnect dropped remote Basement panes automatically after Mac wake, network recovery, or interface handoff.
    func startNetworkReconnect() {
        guard netMonitor == nil else { return }
        wakeObs = NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
            self?.scheduleNetworkReconnect()
            self?.warmTermMetadata()
            self?.warmLocalTmux()
            self?.greenlight.outboxWoke()  // held pings wait for the tails to catch up on what was resolved during the sleep
            self?.greenlight.flushAwayHeld()
            self?.l1s.values.forEach { $0.c.flushAwayHeld() }
        }
        let mon = NWPathMonitor()
        mon.pathUpdateHandler = { [weak self] path in
            guard let self else { return }
            let satisfied = path.status == .satisfied
            if !satisfied { self.wasNetDown = true; return }
            let ifaces = path.availableInterfaces.map(\.name)
            let changed = self.lastNetIfaces != nil && self.lastNetIfaces != ifaces
            self.lastNetIfaces = ifaces
            if self.wasNetDown || changed { self.wasNetDown = false; self.scheduleNetworkReconnect() }
        }
        mon.start(queue: .main)  // serial main queue: strict FIFO ordering and no cross-thread hops
        netMonitor = mon
    }
    func scheduleNetworkReconnect() {
        wakeWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.termWebs.forEach { $0.callJS("window.term && term.networkUp", []) }
        }
        wakeWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5, execute: work)
    }
    var termLoaded = false, treesAgain = false, treesProc: Process?, localTreesProc: Process?, serverTreesObj: [String: Any]?, localTreesObj: [String: Any]?, treesAt = Date.distantPast, localTreesAt = Date.distantPast, localTreesAgain = false, streamTreesAt = Date.distantPast, localStreamTreesAt = Date.distantPast, serverTreesFetched = false, localTreesFetched = false, serverPokedAt = Date.distantPast, localPokedAt = Date.distantPast, treesSkips = [0, 0], metricsAt = Date.distantPast, metricsAsks = 0, termBadges: [Int: Int] = [:], tunnels: [String: Process] = [:], bridgeHostMetrics: [String: [String: Any]] = [:]
    /// Open in editor's app: Zed, Cursor or VS Code, whichever is installed first (cached off MainActor in `termMetadata` with 60s TTL).
    func editorApp() -> (bid: String, url: URL, name: String)? {
        termMetadata.cachedEditorApp().map { ($0.bid, $0.url, $0.name) }
    }
    func tunnelState(_ key: String, _ st: String) {  // a port row's tunnel: opening, open, failed, closed
        termWebs.forEach { $0.callJS("window.term && term.tunnel", [key, st]) }
    }
    func toastTerm(_ web: WKWebView?, _ text: String) {
        web?.callJS("window.term && term.toast", [text])
    }
    private func syncHostMetrics(_ raw: Any?, pushToTerm: Bool = false) {
        if termBridge.onMetrics == nil {
            termBridge.onMetrics = { [weak self] h, m in
                guard let self, JSONSerialization.isValidJSONObject(m) else { return }
                self.bridgeHostMetrics[h] = m
                let patch: [String: Any] = [h: m]
                self.greenlight.updateHostMetrics(patch, defaultHost: host)
                for l in self.l1s.values { l.c.updateHostMetrics(patch, defaultHost: host) }
                if let js = encodeJSONLiteral(patch) {
                    for w in self.termWebs {
                        if self.isWebVisible(w) { w.callJSRawJSON("window.term && term.setHostMetrics", js) }
                        else { self.dirtyTermWebs.insert(ObjectIdentifier(w)) }
                    }
                }
            }
        }
        var merged = bridgeHostMetrics
        if let map = raw as? [String: [String: Any]] {
            for (k, v) in map { merged[k] = v }
        } else if let d = raw as? [String: Any] {
            for (k, v) in extractHostMetrics(["hostMetrics": d], host: host) { merged[k] = v }
        }
        guard !merged.isEmpty else { return }
        greenlight.updateHostMetrics(merged, defaultHost: host)
        for l in l1s.values { l.c.updateHostMetrics(merged, defaultHost: host) }
        if pushToTerm {
            let stripped = merged.mapValues { dict -> [String: Any] in
                var copy = dict; copy.removeValue(forKey: "ts"); return copy
            }
            let sig = Core.jsonKey(stripped)
            guard sig != lastTermMetricsSig else { return }
            lastTermMetricsSig = sig
            if lastTreesObj != nil { lastTreesObj?["hostMetrics"] = merged; lastTreesJSON = nil }
            if let js = encodeJSONLiteral(merged) {
                for w in termWebs {
                    if isWebVisible(w) { w.callJSRawJSON("window.term && term.setHostMetrics", js) }
                    else { dirtyTermWebs.insert(ObjectIdentifier(w)) }
                }
            }
        }
    }

    /// A frame said the stream's listing is unchanged since it last sent one: if a one-off fetch has replaced or staled the
    /// sidebar since, put the stream's listing back (newerTrees still keeps a fetch listed after this frame).
    private func retakeStreamTrees(server: Bool, listedAt: Any?) {
        let last = server ? serverStreamState.lastBasement : localStreamState.lastBasement
        guard let b = streamTreesToRetake(last, fetched: server ? serverTreesFetched : localTreesFetched, fresh: true, listedAt: listedAt) else { return }
        takeTrees(b, server: server)
        // done once the stream's listing is the one shown; a fetch listed after this frame keeps it pending for the next one
        let now = server ? serverTreesObj : localTreesObj
        if (now?["listedAt"] as? NSNumber) == (b["listedAt"] as? NSNumber) { if server { serverTreesFetched = false } else { localTreesFetched = false } }
    }
    /// One feed: a stream frame's `basement` (dash.py stream --trees) is the sidebar, built from the same listing as Center's pucks,
    /// every 5 s. A fresh one keeps the tick's `dash.py trees` away; that fetch stays for a tree op, ↻, and a stream that's down
    /// or an older host's that sends none.
    /// Each host's frames stamp their own time (never treesAt, the fetch's start: a hung fetch is still cut off at 60 s).
    func takeTrees(_ b: [String: Any], server: Bool, refreshClock: Bool = true) {
        if server {
            serverTreesObj = newerTrees(b, over: serverTreesObj)
            initialServerTreesDone = true
            if refreshClock { streamTreesAt = Date() }
            paneReplay.start()
        } else {
            localTreesObj = newerTrees(b, over: localTreesObj)
            initialLocalTreesDone = true
            if refreshClock { localStreamTreesAt = Date() }
        }
        publishTrees()
    }
    /// When the sidebar was last fresh: a trees fetch, or the frames of every host it lists (a Mac whose stream keeps failing
    /// brings the tick's fetch back, however fresh the server's frames are).
    var treesFreshAt: Date {
        treesFresh(fetch: treesAt, server: streamTreesAt, local: localStreamTreesAt, needsLocal: macSide, localFetch: localTreesAt)
    }
    /// One host's side of the sidebar, for treesCall.
    func treesHost(_ side: TreesSide) -> TreesHost {
        let server = side == .server
        let up = (server ? dashProc : localDashProc)?.isRunning == true
        let fetching = (server ? treesProc : localTreesProc) != nil
        let loaded = server ? initialServerTreesDone : initialLocalTreesDone
        return TreesHost(up: up, frameAt: server ? streamTreesAt : localStreamTreesAt,
                         fetchAt: server ? treesAt : localTreesAt, pokedAt: server ? serverPokedAt : localPokedAt,
                         listed: server ? serverTreesObj != nil : initialLocalTreesDone, shown: lastTreesObj != nil,
                         firstRequestPending: !loaded && (fetching || (waitingForFirstFrame && up)))
    }
    /// The sidebar's trees for `ask`, each host on its own (`only`: the one an op ran on), as treesCall decides: a live stream is
    /// left alone, or poked for its next frame now; a host whose stream is down, stale or unanswered, or that never listed, is fetched.
    func wantTrees(_ ask: TreesAsk, only: TreesSide? = nil) {
        let now = Date()
        var calls = [(TreesSide, TreesCall)]()
        for side in [TreesSide.server] + (macSide ? [.mac] : []) where only == nil || only == side {
            var call = treesCall(ask, treesHost(side), now: now)
            if call == .poke {
                if !pokeStream(side) { call = .fetch("down") }  // a stand-in or a closed pipe: no frame is coming
                else if side == .server { serverPokedAt = now } else { localPokedAt = now }
            }
            calls.append((side, call))
        }
        let wants = { (s: TreesSide) in calls.contains { $0.0 == s && $0.1.did == "fetch" } }
        let went = wants(.server) || wants(.mac) ? pushTrees(server: wants(.server), local: wants(.mac)) : (server: false, mac: false)
        for (side, call) in calls {
            // a fetch asked while one's in flight and already queued starts nothing: a skip, not a fetch, in the field's count
            let busy = call.did == "fetch" && !(side == .server ? went.server : went.mac)
            noteTrees(ask, side, busy ? .skip("busy") : call)
        }
    }
    /// A stream's next frame now: a line on its stdin ends dash.py's nap (`_nap`). False when it can't be poked (not running, a
    /// stand-in without our pipe, a pipe that's gone or full: an older dash.py that never reads it); the caller fetches.
    func pokeStream(_ side: TreesSide) -> Bool {
        guard let p = side == .server ? dashProc : localDashProc, p.isRunning,
              let fd = (p.standardInput as? Pipe)?.fileHandleForWriting.fileDescriptor, fd >= 0 else { return false }
        let fl = fcntl(fd, F_GETFL)
        if fl >= 0 && fl & O_NONBLOCK == 0 { _ = fcntl(fd, F_SETFL, fl | O_NONBLOCK) }  // never block the main thread on a full pipe
        var nl: UInt8 = 10
        return Darwin.write(fd, &nl, 1) == 1  // SIGPIPE is ignored: a dead ssh's EPIPE is a -1
    }
    /// The field's count of the drop (diag `trees`, tokens and numbers only): every fetch, poke and visit or action skip, with the
    /// tick's skips since the last one (`skips`; the tick runs every 1–5 s, so those aren't an event each).
    private func noteTrees(_ ask: TreesAsk, _ side: TreesSide, _ call: TreesCall) {
        let i = side == .server ? 0 : 1
        if case .tick = ask, case .skip = call { treesSkips[i] += 1; return }
        Diag.event("trees", ["op": ask.token, "on": side == .server ? "server" : "mac", "did": call.did, "reason": call.why, "skips": treesSkips[i]])
        treesSkips[i] = 0
    }
    /// The terminals' bridges on other hosts report their metrics only when asked: every trees fetch, and every 30 s on the tick
    /// (a live stream keeps the fetches away). The server's and the Mac's ride in the trees.
    func askBridgeMetrics() {
        metricsAt = Date(); metricsAsks += 1
        termBridge.requestMetricsForReady(excluding: Set([TermBridgePool.hostKey(host), "local"]))
    }
    private func publishTrees() {
        Diag.enter("publishTrees"); defer { Diag.leave() }
        let obj = treesToPublish(server: &serverTreesObj, local: &localTreesObj, merge: !isLocalHost(host), primaryHost: host,
                                 serverPending: !initialServerTreesDone,
                                 localPending: !initialLocalTreesDone && macSide)  // a Mac fetch that failed or never runs: the server's word
        if var obj {
            var hm = bridgeHostMetrics
            if let fromTrees = obj["hostMetrics"] as? [String: [String: Any]] {
                for (k, v) in fromTrees { hm[k] = v }
            }
            if !hm.isEmpty { obj["hostMetrics"] = hm }
            if let js = encodeJSONLiteral(obj) {
                lastTreesObj = obj; lastTreesJSON = js
                paneReplay.add(obj["panes"])
                paneReplay.hold(obj["pane_events"], open: Set(termWins.keys))  // a window not loaded yet to take its splits: it gets them when it does
                syncHostMetrics(hm)
                refreshProjects()
                for w in termWebs {
                    dirtyTermWebs.remove(ObjectIdentifier(w))
                    w.callJSRawJSON("window.term && term.workspaces", js)
                }
            } else if !projectsLoaded {
                refreshProjects()
            }
        } else if !projectsLoaded {
            refreshProjects()  // fallback to projects.json so filtered L1 windows never hang on a failed trees fetch
        }
    }

    /// Every installed ADE's worktrees (dash.py trees), where greenlight lives (server) and on this Mac when a remote server is
    /// configured (local), each host's on its own: one in flight takes another when it's done (a refresh is never lost).
    /// Returns, per host, whether a fetch started or was newly queued (one already queued is the same fetch).
    @discardableResult func pushTrees(server: Bool = true, local: Bool = true) -> (server: Bool, mac: Bool) {
        let mac = local && macSide
        let queued = (server: server && treesProc != nil && !treesAgain, mac: mac && localTreesProc != nil && !localTreesAgain)
        if server && treesProc != nil { treesAgain = true }
        if mac && localTreesProc != nil { localTreesAgain = true }
        let goServer = server && treesProc == nil, goMac = mac && localTreesProc == nil
        guard goServer || goMac else { return queued }
        let started = Date(); paneReplay.start()
        askBridgeMetrics()
        if goServer { fetchServerTrees(started) }
        if goMac { fetchLocalTrees(started) }
        return (goServer || queued.server, goMac || queued.mac)
    }
    private func fetchServerTrees(_ started: Date) {
        treesAt = started
        var out = ""
        treesProc = ssh("\(py)/dash.py trees", onLine: { out += $0 }, onExit: { [weak self] _ in
            guard let self else { return }
            let raw = out
            self.streamParseQ.async { [weak self] in
                let parsed = UncheckedBox(value: parsedTrees(raw))
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.treesProc = nil
                    self.initialServerTreesDone = true
                    self.serverTreesObj = afterFetch(self.serverTreesObj, got: parsed.value, frameNewer: self.streamTreesAt > started)
                    self.serverTreesFetched = true
                    self.publishTrees()
                    if self.treesAgain { self.treesAgain = false; self.pushTrees(server: true, local: false) }
                }
            }
        })
    }
    private func fetchLocalTrees(_ started: Date) {
        localTreesAt = started
        var localOut = ""
        localTreesProc = ssh("\(pyCmd(on: "local"))/dash.py trees", on: "local", onLine: { localOut += $0 }, onExit: { [weak self] _ in
            guard let self else { return }
            let raw = localOut
            self.streamParseQ.async { [weak self] in
                let parsed = UncheckedBox(value: parsedTrees(raw))
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.localTreesProc = nil
                    self.initialLocalTreesDone = true
                    defer { if self.localTreesAgain { self.localTreesAgain = false; self.pushTrees(server: false, local: true) } }
                    let got = parsed.value
                    guard got != nil || self.serverTreesObj != nil else { return }  // no trees from either host: nothing to publish
                    self.localTreesObj = afterFetch(self.localTreesObj, got: got, frameNewer: self.localStreamTreesAt > started)  // as the server's
                    self.localTreesFetched = true
                    self.publishTrees()  // a failed one: the server's payload again, its own listOk now (localPending over)
                }
            }
        })
    }

    /// The orbs ride with the dashboard: shown while it's up (unless Settings → Appearance turns them off), at normal
    /// window level so other apps cover them, and raised back over the dashboard whenever a click would bury them.
    /// They're child windows of the dashboard, kept inside it: they move with it, and a resize pulls them back in.
    /// One orb, two faces: in the Basement the green light (only while its sidebar is open) goes up; in Greenlight the terminal button goes down.
    func syncOrbs() {
        guard !riding else { return }
        let host = orbHost
        guard host.isVisible, host.isOnActiveSpace else { return }  // else it'd land in whatever Space is in front
        orbState.up = !upstairs
        if greenlight.orbsHidden || (!upstairs && !termSide) { hideFloaters(); return }
        if termOrb.parent !== host { hideFloaters() }
        if !termOrb.isVisible {
            if let k = keepAt {  // ponytail: clamped into the new level's area, so a spot outside it (the chat, the footer) still shifts
                let a = orbArea, w = termOrb.frame.size
                ud.set(NSStringFromPoint(NSPoint(x: a.maxX - k.x - w.width / 2, y: k.y - w.height / 2 - a.minY)), forKey: "termOrbOff")
            }
            keepAt = nil; placeOrb(termOrb); host.addChildWindow(termOrb, ordered: .above) }
    }
    var orbHost: NSWindow { upstairs ? window : termWindow }

    // MARK: Floor navigation & full-screen Space sharing state (methods in FloorNavigator.swift)
    var fsShare: (host: NSWindow, guest: NSWindow, frame: NSRect, zoom: (AnyObject?, Selector?))?
    var preFullScreen = [ObjectIdentifier: NSRect](), fsClosing = false
    var hostLook: (bar: Floors, chip: ProjectChip, close: (AnyObject?, Selector?))?  // a share's host's own title bar, while it shows the guest's (mirrorBar)
    var restoreFrames = [ObjectIdentifier: NSRect]()  // per window: a guest left on another monitor's Space keeps its own
    var stayOn: (w: NSWindow, closing: Bool, host: NSWindow)?
    var rideTo: NSWindow?  // the level a ride is bringing in (it sets that one's alpha to 1 at its end)
    var upstairs = false, riding = false, termSide = false, rideWin: NSPanel?, keepAt: NSPoint?
    var lastQueue = Date.distantPast
    var rideNext: Bool?  // a switch asked for mid-ride: the last one runs when it lands, never dropped

    /// The dashboard pane (left of the chat) on screen, less the page's context rail (--dock-w 64) and footer (--foot-h 32)
    /// so the orb never covers them, and a small margin.
    var orbArea: NSRect {
        if !upstairs {  // the terminal window, less the Basement's footer (28, while the sidebar shows, which is when the orb does)
            let r = termWindow.convertToScreen(termWindow.contentLayoutRect)
            return NSRect(x: r.minX, y: r.minY + 28, width: r.width, height: r.height - 28).insetBy(dx: 8, dy: 8)
        }
        let d = split.arrangedSubviews[0], r = window.convertToScreen(d.convert(d.bounds, to: nil))
        return NSRect(x: r.minX, y: r.minY + 32, width: r.width - 64, height: r.height - 32).insetBy(dx: 8, dy: 8)
    }
    func splitViewDidResizeSubviews(_ n: Notification) { if termOrb.isVisible { placeOrb(termOrb) }; scheduleSessionSave() }
    /// Saved as an offset from the window's bottom-right corner, where it starts.
    func placeOrb(_ p: NSWindow) {
        let a = orbArea, s = p.frame.size
        let off = ud.string(forKey: "termOrbOff").map(NSPointFromString) ?? NSPoint(x: 8, y: 8)
        p.setFrameOrigin(NSPoint(x: min(max(a.maxX - off.x - s.width, a.minX), a.maxX - s.width), y: min(max(a.minY + off.y, a.minY), a.maxY - s.height)))
    }
    func saveOrb(_ p: NSWindow?, _ key: String) {
        guard let p else { return }
        let a = orbArea; ud.set(NSStringFromPoint(NSPoint(x: a.maxX - p.frame.maxX, y: p.frame.minY - a.minY)), forKey: key)
    }
    func windowDidResize(_ n: Notification) {
        // its parent, not orbHost: that reads the lazy termWindow, and this fires while termWindow is being made
        if termOrb.isVisible, n.object as? NSWindow === termOrb.parent { placeOrb(termOrb) }
    }
    // only when its own window is in front: ordering a child window front drags its parent over whatever you clicked (a New window)
    func raiseOrbs() { DispatchQueue.main.async { [self] in if termOrb.isVisible, let p = termOrb.parent, p === NSApp.keyWindow { termOrb.orderFront(nil) } } }

    /// The dashboard went away: its orb goes with it.
    func hideFloaters() { termOrb.parent?.removeChildWindow(termOrb); termOrb.orderOut(nil) }

    func windowShouldClose(_ w: NSWindow) -> Bool {
        if chatWindowLoaded && w === chatWindow { popChat(out: false); return false }
        if let l = l1s.values.first(where: { $0.chatWin === w }) { popChat(l, out: false); return false }  // an L1's chat, back on its window's wall
        if NSApp.currentEvent?.type != .keyDown, closeShare(w) { return false }  // the didExit that follows hides the host; the guest's gone already
        if let wid = termWins.first(where: { $0.value === w })?.key {  // ⌘W closes the tab; the close button hides the orb's window (shells kept), closes a New window one (shells killed)
            if NSApp.currentEvent?.type == .keyDown { (w.contentView as? WKWebView)?.callJS("window.term && term.closeTab", []) }
            else if wid == 0 { w.orderOut(nil); hideFloaters(); scheduleSessionSave() }
            else if let l = basementOwner(wid) { l1Up(l) }  // a second Center's Basement: up to it, shells kept (as the main one's hides; its Center's closes both)
            else { closeTermWindow(wid) }
            return false
        }
        if let v = viewWindows.first(where: { $0.value === w })?.key { attach(v); return false }
        if let l = l1s.values.first(where: { $0.w === w }) { closeL1(l) }
        if w === window { hideFloaters() }
        return true
    }
    func emitCheckIn(_ r: CheckInRecord?) {
        guard let r, !Core.suppressNotifyDiag else { return }
        Diag.event("checkin", ["via": r.via, "state": r.state, "secs": r.secs, "acted": r.acted])
    }
    func noteCheckInAction() { checkIn.noteAction() }
    func applicationDidBecomeActive(_ n: Notification) {
        adjustTickCadence()
        flushDirtyWebs()
        if !unittest { warmTermMetadata() }
        syncGlance(refreshPucks: false)
        emitCheckIn(checkIn.begin(via: "app", state: glance.desk.state))
        if chatShown { greenlight.missed = 0 }
        for l in l1s.values where l.chatShown { l.c.missed = 0 }
        if (windowLoaded && window.isVisible) || l1s.values.contains(where: { $0.w.isVisible }) { greenlight.unread = 0; tick(); raiseOrbs() }
    }
    func applicationDidResignActive(_ n: Notification) {
        adjustTickCadence()
        emitCheckIn(checkIn.end(via: "app"))
    }
    func applicationWillHide(_ n: Notification) {
        mainCenterOpenBeforeHide = isMainCenterOpen
        mainBasementOpenBeforeHide = isMainBasementOpen
    }
    func applicationDidUnhide(_ n: Notification) {
        mainCenterOpenBeforeHide = false; mainBasementOpenBeforeHide = false
        flushDirtyWebs()
    }

    private var tickInterval: TimeInterval = 0
    private var lastThemeVarsKey = "", lastThemeVarsVal = ""
    private var pushedBellSig = "", pushedDecisionsSig = ""
    private var lastGlanceScopes = [ProjectScope]()
    private var rawGlanceTasks: [[String: Any]] = []

    func pushDecisionsIfNeeded() {
        let now = Date()
        let hasExpiredApproval = greenlight.msgs.contains { !$0.approvals.isEmpty && $0.decided == nil && ($0.approvalsAt.map { now.timeIntervalSince($0) >= Core.approvalTTL } ?? false) }
        let dSig = greenlight.deskStateSig()
        let dqSig = "\(greenlight.questionsRev):\(greenlight.pucksRev):\(greenlight.approvalsRev):\(greenlight.run != nil):\(greenlight.clearing != 0):\(greenlight.isClaude):\(dSig):\(host):\(greenlight.chatHost):\(pushedRepos)"
        if pushedDecisions.isEmpty || hasExpiredApproval || pushedDecisionsSig != dqSig {
            pushedDecisionsSig = dqSig
            let d = greenlight.decisions(pingsFrom: nil)
            let dq = Core.jsonKey(d)
            if pushedDecisions != dq { pushedDecisions = dq; mainWebs.forEach { $0.callJS("window.mc && mc.decisions", [d]) } }
        }
        for l in l1s.values {
            let lExpired = l.c.msgs.contains { !$0.approvals.isEmpty && $0.decided == nil && ($0.approvalsAt.map { now.timeIntervalSince($0) >= Core.approvalTTL } ?? false) }
            let lSig = "\(greenlight.questionsRev):\(greenlight.pucksRev):\(l.c.questionsRev):\(l.c.approvalsRev):\(l.c.run != nil):\(l.c.clearing != 0):\(l.c.isClaude):\(dSig):\(host):\(l.c.chatHost):\(l.pushedRepos)"
            if l.pushedDecisions.isEmpty || lExpired || l.pushedDecisionsSig != lSig {
                l.pushedDecisionsSig = lSig
                let d = l.c.decisions(pingsFrom: greenlight)
                let dq = Core.jsonKey(d)
                if l.pushedDecisions != dq { l.pushedDecisions = dq; l.web.callJS("window.mc && mc.decisions", [d]) }
            }
        }
    }

    private func scheduleTickTimer(interval: TimeInterval) {
        guard tickInterval != interval else { return }
        tickInterval = interval
        timer?.invalidate()
        let t = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in self?.tick() }
        t.tolerance = interval >= 5 ? 0.5 : 0.1
        timer = t
    }

    func adjustTickCadence() {
        let fast = uitest || NSApp?.isActive == true || treesProc != nil || localTreesProc != nil
            || greenlight.run != nil || l1s.values.contains(where: { $0.c.run != nil })
            || tab.isVisible || greenlight.prompting || !(hintCore ?? greenlight).hint.isEmpty
        scheduleTickTimer(interval: fast ? 1 : 5)
    }

    /// Periodic UI sync and menubar icon update: idle mark when quiet, lit mark + elapsed while working, idle + count for unread pings.
    func tick() {
        Diag.enter("tick"); defer { Diag.leave() }
        adjustTickCadence()
        flushDirtyWebs()
        if hintStale { (hintCore ?? greenlight).hint = "" }  // a window hidden or moved mid-hover: drop the hint
        if greenlight.prompting, tab.isVisible != NSApp.isActive { NSApp.isActive ? tab.orderFront(nil) : tab.orderOut(nil) }  // the prompt waits with the recorder
        if case let t = l1Title(l1Floor.project), window.title != t { window.title = t }  // the Window menu tells the Greenlight Centers apart
        if NSApp.appearance?.name != appAppearance?.name { NSApp.appearance = appAppearance; palettePanel?.appearance = appAppearance }  // Settings › Appearance: System, Light or Dark, every window
        if let p = glancePop, p.isShown, p.appearance?.name != appAppearance?.name { p.appearance = appAppearance }
        if pushedDark != isDark { pushedDark = isDark; greenlight.look += 1 }  // the appearance flipped, so every view re-renders
        if pushedTerm != theme.name { pushedTerm = theme.name  // the terminals' chrome follows the mode; their screens stay as they are
            let m = termMode; termWebs.forEach { $0.callJS("window.term && term.mode", [m["mode"]!, m["lightBg"]!, m["lightFg"]!]) }
            if projectsLoaded { refreshProjects() } }
        if greenlight.run != nil { greenlight.now = Date() }
        greenlight.checkIn()
        greenlight.deskReady = deskInputsReady
        greenlight.checkRound(now: greenlight.awayClock(), calendar: greenlight.awayCalendar)
        greenlight.checkBrief(now: greenlight.awayClock(), calendar: greenlight.awayCalendar)
        greenlight.watchTurn()  // one held back by a running turn or the 5-minute gap
        greenlight.flushAwayHeld()
        if let p = treesProc, Date().timeIntervalSince(treesAt) > 60 { p.terminate() }  // hung (a dead link, a sleep): its exit marks the list stale, the next tick asks again
        if let p = localTreesProc, Date().timeIntervalSince(localTreesAt) > 60 { p.terminate() }  // the Mac's, as the server's
        // keep workspaces and Basement pane states fresh while hidden (auto-run and background-tab alerts): a live stream does; a host
        // whose stream is down or stale is fetched every 30 s (a terminal window up) or 60 s; one that never listed, every 10 s
        // while the sidebar shows nothing
        wantTrees(.tick(every: !termLoaded ? .infinity : termWins.values.contains(where: \.isVisible) ? 30 : devDir == nil ? 60 : .infinity))
        if Date().timeIntervalSince(metricsAt) > 30 { askBridgeMetrics() }
        syncOrbs()
        let scopes = openWindowScopes().map(\.scope)
        let nowForApprovals = Date()
        let openApprovals = greenlight.hasPendingApproval
            ? greenlight.msgs.filter { $0.decided == nil && !$0.approvals.isEmpty && ($0.approvalsAt.map { nowForApprovals.timeIntervalSince($0) < Core.approvalTTL } ?? true) }.count
            : 0
        let deskSig = "\(greenlight.deskStateSig()):\(greenlight.questionsRev):\(greenlight.pucksRev):\(greenlight.approvalsRev):\(openApprovals):\(glance.counts.working)"
        if lastGlanceScopes != scopes || lastDeskSig != deskSig {
            lastDeskSig = deskSig
            syncGlance(refreshPucks: lastGlanceScopes != scopes)
        }
        let bellSig = "\(greenlight.questionsRev):\(greenlight.pucksRev):\(greenlight.inboxOpen):\(host):\(greenlight.chatHost):\(pushedRepos)"
        if pushedBell.isEmpty || pushedBellSig != bellSig {
            pushedBellSig = bellSig
            let mainCount = greenlight.scopedWaiting.count
            let bell = "\(mainCount), \(greenlight.inboxOpen), \(greenlight.askedJSON)"  // re-pushed whenever a question changes, not only the count
            if pushedBell != bell {
                pushedBell = bell
                broadcastJS("window.mc && mc.bell", [mainCount, greenlight.inboxOpen, greenlight.asked])
                glance.update(asked: appScopedAskedWorkspaces)
                let asked = askedWorkspaces.sorted(); termWebs.forEach { $0.callJS("window.term && term.asked", [asked]) }
            }
        }
        pushDecisionsIfNeeded()
        let orb = greenlight.orbsHidden ? "0px" : "72px"  // the shelf keeps the orb's 56pt and some air clear at its right end
        if pushedOrb != orb { pushedOrb = orb; fluid.callJS("((v) => { document.documentElement.style.setProperty('--orb-w', v); window.render && render(); })", [orb]) }
        if !waitingDash.isEmpty || pushedRepos.isEmpty { syncDashPaths() }
        for l in l1s.values {  // the other Greenlight Center windows: their own projects, their own chat pane
            if case let chat = "\(!l.chatHidden),\(l.c.missed)", l.pushedChat != chat { l.pushedChat = chat; l.web.callJS("window.mc && mc.chat", [!l.chatHidden, l.c.missed]) }  // its chat toggle
            if case let t = l1Title(l.floor.project), l.w.title != t { l.w.title = t; l.chatWin?.title = t }  // the Window menu tells them apart
            if l.c.run != nil { l.c.now = Date() }
            l.c.flushAwayHeld()
            l.c.serverConnected = greenlight.serverConnected
            let wantConnected = isLocalHost(l.c.chatHost) ? true : greenlight.serverConnected
            if l.c.run == nil, l.c.connected != wantConnected { l.c.connected = wantConnected }
        }
        if pushedLocal != greenlight.localShown { pushedLocal = greenlight.localShown
            termWebs.forEach { $0.callJS("window.term && term.localName", [pushedLocal]) } }
        if pushedSlide != greenlight.sidebarSlide { pushedSlide = greenlight.sidebarSlide; termWebs.forEach { $0.callJS("window.term && term.slide", [greenlight.sidebarSlide]) } }
        if pushedMotion != greenlight.rideTime { pushedMotion = greenlight.rideTime
            (Array(termWins.values) + [window]).forEach { $0.animationBehavior = greenlight.rideTime > 0 ? .default : .none } }  // Animations off: no zoom in or out as a level comes or goes
        let chat = "\(!chatHidden),\(greenlight.missed)"
        if pushedChat != chat { pushedChat = chat; mainWebs.forEach { $0.callJS("window.mc && mc.chat", [!chatHidden, greenlight.missed]) } }
        let colors = themeVars()
        if pushedMono != codeFont + colors {  // the dashboard's logs: Settings' code font, Nerd Font icons full-size like the terminal's
            pushedMono = codeFont + colors
            let stack = #""\#(codeFont)", "Symbols Nerd Font", "Hack Nerd Font", "MesloLGS Nerd Font", "MesloLGS NF", ui-monospace, Menlo, monospace"#
            let js = String(data: (try? JSONSerialization.data(withJSONObject: [stack])) ?? Data(), encoding: .utf8) ?? "[]"
            webs.forEach { $0.evaluateJavaScript("(s => { s.setProperty('--mono', \(js)[0]); \(colors) })(document.documentElement.style)") }  // safety-ok: JSONSerialization stack + ThemeBridge themeVars
            termWebs.forEach(termTheme)  // the Basement's too, open or not (its terminals' font, its chrome's accent)
            if !unittest { warmTermMetadata() }
            ([greenlight] + l1s.values.map(\.c)).forEach { $0.canvas.retheme() }  // the chat canvases wear the theme too (#208)
        }
        if chatWindowLoaded && chatWindow.title != greenlight.name { chatWindow.title = greenlight.name }
        guard let b = item?.button else { return }
        // Touch the status item only on change: any menubar update keeps a full-screen window's title bar pinned down.
        let chiefRunning = greenlight.run != nil
        let markState = currentMenuBarMarkState
        let badgeCount = menuBarBadgeCount
        let title = menuBarTitle(devName: devName, chiefElapsed: greenlight.run.map { fmt(Date().timeIntervalSince($0.start)) }, bannerWaiting: badgeCount)
        let key = "\(markState.isWorking)|\(markState.needsYou)|\(chiefRunning)"
        if key != starKey {
            starKey = key
            b.image = GreenlightMark.menuBarImage(working: markState.isWorking, needs: markState.needsYou)  // monochrome template always (§8.4, #650)
            item?.length = chiefRunning && devName == nil && badgeCount == 0 ? 64 : NSStatusItem.variableLength  // fixed while the timer ticks alone, or menubar icons jitter each second
        }
        if b.title != title { b.title = title }
        let tip = devName.map { "Dev copy of the \($0) workspace · \(glance.desk.line)" } ?? glance.desk.line
        if b.toolTip != tip { b.toolTip = tip }
    }
    var starKey = ""

    /// What a page needs to wear the app's choices (§2.3, §2.5): its data-accent, which the pages' token sets pick the accent up
    /// from, and --mc-* only for a choice that isn't the default: a terminal theme of your own (its surfaces and text) or an accent
    /// other than Signal (for the pages not yet on the tokens). The defaults send none, so every page looks as designed.
    func themeVars() -> String {
        let key = "\(theme.name)|\(isDark)|\(accentSet.id)"
        if key == lastThemeVarsKey { return lastThemeVarsVal }
        func css(_ c: NSColor) -> String {
            let c = c.usingColorSpace(.sRGB) ?? c
            return String(format: "#%02X%02X%02X", Int(c.redComponent * 255 + 0.5), Int(c.greenComponent * 255 + 0.5), Int(c.blueComponent * 255 + 0.5))
        }
        let own = theme.name != (theme.dark ? "Greenlight" : "GitHub Light"), a = accentSet, tinted = a.id != "signal"
        let vars: [(String, String?)] = [("bg", theme.bg), ("surface", theme.blend(0.05)), ("raised", theme.blend(0.1)),
                                         ("text", theme.fg), ("text2", theme.blend(0.82)), ("dim", theme.blend(0.6))].map { ($0.0, own ? css($0.1) : nil) }
            + [("accent", tinted ? "#" + dsHex(a.solid, dark: isDark) : nil), ("on-accent", tinted ? "#" + dsHex(a.onSolid, dark: isDark) : nil)]
        let res = "document.documentElement.dataset.accent = '\(a.id)'; "  // one of three fixed ids
            + vars.map { k, v in v.map { "s.setProperty('--mc-\(k)', '\($0)');" } ?? "s.removeProperty('--mc-\(k)');" }.joined(separator: " ")
        lastThemeVarsKey = key
        lastThemeVarsVal = res
        return res
    }

    /// The menu bar icon: the glance, the window or the compact menu, as Settings › General › Menu bar click says (menuClickTarget).
    @objc func click() {
        let e = NSApp.currentEvent, right = e?.type == .rightMouseUp || e?.modifierFlags.contains(.control) == true
        switch menuClickTarget(right: right, pref: greenlight.menuClick) {
        case .glance: toggleGlance()
        case .window: closeGlance(); toggle()
        case .menu: closeGlance(); compactMenu()
        }
    }

    /// The right-click menu: Voice's engine and shortcut, and Quit.
    func compactMenu() {
        let menu = NSMenu()
        let voice = NSMenu()
        for (i, (id, title)) in engines.enumerated() {
            let e = voice.addItem(withTitle: title, action: #selector(pickEngine(_:)), keyEquivalent: "")
            e.target = self
            e.tag = i
            e.state = greenlight.engine == id ? .on : .off
        }
        voice.addItem(.separator())
        voice.addItem(withTitle: "Shortcut: \(greenlight.shortcut)  —  Change…", action: #selector(setShortcut), keyEquivalent: "").target = self
        voice.addItem(withTitle: "Choose Whisper model…", action: #selector(pickModel), keyEquivalent: "").target = self
        voice.addItem(withTitle: "Set OpenAI key…", action: #selector(setKey), keyEquivalent: "").target = self
        menu.addItem(withTitle: "Voice", action: nil, keyEquivalent: "").submenu = voice
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Greenlight", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item?.menu = menu
        item?.button?.performClick(nil)
        item?.menu = nil
    }

    /// The glance (MenuBarPopover.swift): a transient popover under the icon; a click outside, Esc or the icon again closes it.
    func toggleGlance() {
        if let p = glancePop, p.isShown { p.performClose(nil); return }
        if shouldSuppressGlanceReopen(closedOnIconAt: glanceClosedOnIconAt) { glanceClosedOnIconAt = .distantPast; return }
        guard let b = item?.button else { return }
        syncGlance()
        emitCheckIn(checkIn.begin(via: "glance", state: glance.desk.state))
        let p = NSPopover()
        p.behavior = .transient  // closes on a click outside and on Esc
        p.animates = greenlight.rideTime > 0  // Animations off: it appears and goes at once
        p.appearance = appAppearance
        p.delegate = self
        let host = NSHostingController(rootView: GlanceView(c: greenlight, v: greenlight.voice, g: glance) { [weak self] a in self?.glanceDid(a) })
        host.sizingOptions = [.preferredContentSize]
        p.contentViewController = host
        glancePop = p
        NSApp.activate(ignoringOtherApps: true)  // the popover takes the keys (Esc, ⌘Q) only while Greenlight is active
        p.show(relativeTo: b.bounds, of: b, preferredEdge: .minY)
        p.contentViewController?.view.window?.makeKey()
    }
    func closeGlance() {
        glanceClosedOnIconAt = .distantPast
        if let p = glancePop, p.isShown { p.performClose(nil) }
    }
    func popoverWillClose(_ n: Notification) {
        guard (n.object as? NSPopover) === glancePop else { return }
        if let e = NSApp.currentEvent, (e.type == .leftMouseDown || e.type == .rightMouseDown),
           let b = item?.button, e.window === b.window {
            glanceClosedOnIconAt = Date()
        }
    }
    func popoverDidClose(_ n: Notification) {
        if (n.object as? NSPopover) === glancePop {
            glancePop = nil
            emitCheckIn(checkIn.end(via: "glance"))
        }
    }

    /// The workspaces waiting pings name: they count as needing you, as the dashboard lifts their hexes (mc.bell's asked).
    /// Cleanup pings don't lift finished workspaces out of Done into active Workspaces; those carry their own `cleanup_skip` badge.
    var askedWorkspaces: Set<String> { Set(greenlight.waiting.filter { $0.kind != "cleanup" }.flatMap { q in (q.ws ?? []).map { askedKey($0, q.host) } }) }
    /// Waiting pings scoped to the union of open windows' selected projects (for Glance counts; #664).
    var appScopedAskedWorkspaces: Set<String> { Set(greenlight.appScopedWaiting.filter { $0.kind != "cleanup" }.flatMap { q in (q.ws ?? []).map { askedKey($0, q.host) } }) }
    /// Menu bar needs-you count: only open banner-level items in app scope (#650, #664).
    var menuBarBadgeCount: Int { greenlight.appScopedBannerWaiting.count }
    /// Menu bar mark state (#650): lit means agents (or Chief) are working; needs-you appears only when a banner-level item waits.
    var currentMenuBarMarkState: MenuBarMarkState {
        menuBarMarkState(agentsWorking: glance.counts.working > 0 || greenlight.run != nil, bannerWaiting: menuBarBadgeCount)
    }

    /// One tap in the glance: it closes, then this happens (Quiet and inline answers keep it open).
    func glanceDid(_ a: GlanceAction) {
        noteCheckInAction()
        switch a {
        case .quiet: greenlight.quiet.toggle(); syncGlance(refreshPucks: false); return
        case .answer(let qid, let option):
            if let q = greenlight.waiting.first(where: { $0.id == qid }) {
                greenlight.recordPingOpen(q, via: "glance")
                let targetCore: Core? = {
                    guard q.ping else { return nil }
                    if case let .l1(id) = selectBannerTarget(ws: q.targetWorkspaces, pingHost: greenlight.askedOn(q), openWindows: openWindowScopes(),
                                                             keyTarget: keyBannerTarget(), pucks: greenlight.pucks, trees: currentTrees) {
                        return l1s[id]?.c
                    }
                    return nil
                }()
                greenlight.answer(q, option, replyTo: targetCore)
            }
            syncGlance(); return
        default: break
        }
        closeGlance()
        switch a {
        case .filter(let k):
            greenlight.inboxOpen = false; greenlight.settingsOpen = false
            show(); web(showing: "hex").callJS("window.mc && mc.glance", [k])
        case .tasks:
            greenlight.inboxOpen = false; greenlight.settingsOpen = false
            if case let .l1(id) = selectTasksTarget(tasks: rawGlanceTasks, openWindows: openWindowScopes(), keyTarget: keyBannerTarget(),
                                                    pucks: greenlight.pucks, trees: currentTrees),
               let l = l1s[id] {
                if l.down { l1Up(l) } else { presentWindow(l.w) }
                l.web.callJS("window.mc && mc.glance", ["tasks"])
            } else {
                show(); web(showing: "hex").callJS("window.mc && mc.glance", ["tasks"])
            }
        case .round:
            greenlight.inboxOpen = false; greenlight.settingsOpen = false
            show()
            if let pr = greenlight.pendingRound {
                let settled = greenlight.roundBannerSettled(slot: pr.slot, settled: pr.settled)
                web(showing: "hex").callJS("window.mc && mc.round", [["slot": pr.slot, "settled": settled]])
            } else {
                web(showing: "hex").callJS("window.mc && mc.queue", [true])
            }
        case .center: goUp()  // as the other ways up: Center rings the tab's workspace; mid-ride it queues
        case .basement: followDown(); basement()
        case .voice:  // the glance's switch is the main chat's voice (a start there stops another window's: Voice.start)
            let v = greenlight.voice
            if !v.on && !v.starting { setChat(hidden: false); NSApp.activate(ignoringOtherApps: true) }
            v.toggle()
        case .inbox:
            greenlight.settingsOpen = false
            let ownIDs = Set(greenlight.scopedWaiting.map(\.id))
            if greenlight.appScopedWaiting.contains(where: { !ownIDs.contains($0.id) }) { greenlight.inboxShowAll = true }
            greenlight.inboxOpen = true
            show()
        case .open(let name):
            if case let .l1(id) = selectBannerTarget(ws: [name], pingHost: nil, openWindows: openWindowScopes(), keyTarget: keyBannerTarget(), pucks: greenlight.pucks, trees: currentTrees),
               let l = l1s[id] {
                if l.down { l1Up(l) } else { presentWindow(l.w) }
                l.c.openPage(name)
            } else {
                greenlight.openPage(name)
            }
        case .quit: NSApp.terminate(nil)
        case .quiet, .answer: break
        }
    }

    @objc func pickEngine(_ m: NSMenuItem) { greenlight.engine = engines[m.tag].0 }

    @objc func pickModel() {
        let p = NSOpenPanel()
        p.message = "Pick a whisper.cpp ggml model (.bin)"
        p.directoryURL = URL(fileURLWithPath: whisperModel()).deletingLastPathComponent()
        NSApp.activate(ignoringOtherApps: true)
        if p.runModal() == .OK, let u = p.url { ud.set(u.path, forKey: "whisperModel") }
    }

    /// Jev's key: stored by decide.py where greenlight runs (it reads it there), not in this Mac's Keychain.
    func setTypesafeKey() {
        let a = NSAlert()
        a.messageText = "TypeSafe API key"
        a.informativeText = "Stored by decide.py on \(host.isEmpty || host == "local" ? "this Mac" : host) (GREENLIGHT_HOME/secrets, readable only by you). Used only for Jev, System One's quick decisions. Leave empty to remove it; TYPESAFE_API_KEY is used then, if it’s set."
        let f = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        a.accessoryView = f
        a.addButton(withTitle: "Save")
        a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = f
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        greenlight.setSystemOneKey(f.stringValue.trimmingCharacters(in: .whitespacesAndNewlines))
    }
    @objc func setKey() { askKey("openai", "OpenAI API key", "the OpenAI Whisper engine and GPT-Live voice mode") }
    func askKey(_ account: String, _ title: String, _ use: String) {
        let a = NSAlert(), env = account == "openai" ? openAIEnv : account == "gemini" ? geminiEnv : nil
        a.messageText = title
        a.informativeText = "Stored in your login Keychain. Used only for \(use). Leave empty to remove it\(env.map { "; \($0.name) is used then, if it’s set" } ?? "")."
        let f = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        a.accessoryView = f
        a.addButton(withTitle: "Save")
        a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = f
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let v = f.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        if keychain(account, set: v) == nil {
            let action = v.isEmpty ? "remove" : "save"
            greenlight.msgs.append(Msg(.note, "Couldn't \(action) the \(title) in your Keychain. Try again, or allow Greenlight if the Keychain asks."))
            env?.forget()
        } else if let env, v.isEmpty {
            env.forget { hasEnv in
                if hasEnv { LivePreview.shared.keyChanged(account, to: "", hasFallback: true) }
            }
        } else {
            LivePreview.shared.keyChanged(account, to: v)
            env?.forget()
        }
        if account == "elevenlabs" || account == "gemini" { Speech.shared.warm(); greenlight.objectWillChange.send() }
    }

    /// The next key press with a modifier, while the window is open, becomes the voice shortcut. Esc cancels.
    var capture: Any?
    var vimMonitor: Any?, orbMonitor: Any?, floorMonitor: Any?, pttMonitor: Any?
    @objc func setShortcut() {
        show()
        recordShortcut()
        greenlight.hint = Core.keyPrompt  // after keying is on: showTab centres it on the window
    }
    func cancelShortcutCapture() {
        if let c = capture { NSEvent.removeMonitor(c); capture = nil }
        if greenlight.keying { greenlight.keying = false }
        if greenlight.hint == Core.keyPrompt { greenlight.hint = "" }
    }
    /// Settings' Change…: the recorder shows in place of the keys there, not in the chat's hint.
    func recordShortcut() {
        guard capture == nil else { return }
        greenlight.keying = true
        capture = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] e in
            guard let self else { return e }
            let f = e.modifierFlags
            let mods = (f.contains(.control) ? controlKey : 0) | (f.contains(.option) ? optionKey : 0)
                | (f.contains(.shift) ? shiftKey : 0) | (f.contains(.command) ? cmdKey : 0)
            if e.keyCode != kVK_Escape && mods & (controlKey | optionKey | cmdKey) == 0 { return nil }  // keep waiting
            if e.keyCode != kVK_Escape {
                greenlight.voiceMods = mods
                greenlight.voiceCode = Int(e.keyCode)
                greenlight.voiceKey = (e.charactersIgnoringModifiers ?? "?").uppercased()
                registerVoice()
            }
            greenlight.hint = ""
            greenlight.keying = false
            if let c = capture { NSEvent.removeMonitor(c); capture = nil }
            return nil
        }
    }

    /// ⌃⌥M toggles the window from anywhere; the voice shortcut (⌃⌥V by default) starts/stops dictation.
    /// Carbon hot keys need no Accessibility permission.
    func hotKey() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, ev, _ in
            var id = EventHotKeyID()
            GetEventParameter(ev, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &id)
            DispatchQueue.main.async {
                if id.id == 2 {
                    if !delegate.window.isVisible { delegate.show() }
                    delegate.greenlight.toggleVoice()
                } else {
                    delegate.toggle()
                }
            }
            return noErr
        }, 1, &spec, nil, nil)
        var ref: EventHotKeyRef?
        RegisterEventHotKey(UInt32(kVK_ANSI_M), UInt32(controlKey | optionKey), EventHotKeyID(signature: 0x4D434846, id: 1),
                            GetApplicationEventTarget(), 0, &ref)
        registerVoice()
    }

    var voiceRef: EventHotKeyRef?
    func registerVoice() {
        if let r = voiceRef { UnregisterEventHotKey(r) }
        RegisterEventHotKey(UInt32(greenlight.voiceCode), UInt32(greenlight.voiceMods), EventHotKeyID(signature: 0x4D434846, id: 2),
                            GetApplicationEventTarget(), 0, &voiceRef)
    }

    func applicationWillTerminate(_ n: Notification) {
        emitCheckIn(checkIn.end())
        flushSessionState()  // capture full-screen share & window state before dropShare tears it down
        dropShare()  // a guest's autosaved frame: the floors' own, not the screen's
        Core.quitting = true  // the chats' ssh processes end below; their turns go on and are followed at the next launch
        tunnels.values.forEach { $0.terminate() }
        rpcProcs.values.forEach { if $0.proc.isRunning { $0.proc.terminate() } }; rpcProcs.removeAll()
        discardStandbyTermWeb()
        discardAllPreopens()
        termBridge.stopAll()
        sshMux.stopAll()
        sshRpcMux?.stopAll(); sshRpcMux = nil
        flushTermStates()
        greenlight.flushPersistence()
        l1s.values.forEach { $0.c.flushPersistence() }
        historyProcs.values.forEach { $0.terminate() }; historyProcs.removeAll()
        wakeWork?.cancel(); wakeWork = nil
        netMonitor?.cancel(); netMonitor = nil
        if let o = wakeObs { NSWorkspace.shared.notificationCenter.removeObserver(o); wakeObs = nil }
        dashProc?.terminate(); dashProc = nil
        localDashProc?.terminate(); localDashProc = nil
        greenlight.outboxProc?.terminate(); greenlight.outboxProc = nil
        greenlight.localOutboxProc?.terminate(); greenlight.localOutboxProc = nil
        greenlight.proc?.terminate(); greenlight.proc = nil
        treesProc?.terminate(); treesProc = nil
        localTreesProc?.terminate(); localTreesProc = nil
        if !greenlight.voice.idle { greenlight.voice.stopAll() }
        l1s.values.forEach { $0.c.proc?.terminate(); if !$0.c.voice.idle { $0.c.voice.stopAll() } }
        Speech.shared.stop()
        uitestServer?.stop()
        if let suite = uitestSuiteName, uitestSuiteKept == nil { dropDomain(suite) }  // a kept one is the test's to remove
        try? FileManager.default.removeItem(atPath: Diag.marker)  // a clean quit: no prev_crash next launch
    }  // port tunnels die with the app
    /// Opening the app again (Dock, Spotlight, Finder, `open`) shows the window.
    func applicationShouldHandleReopen(_ s: NSApplication, hasVisibleWindows: Bool) -> Bool { upstairs ? show() : basement(); return false }

    var keysShown = 0  // how often show() handed Center the keys followUp left it (keysOnShow); --uitest's state reads it
    /// Greenlight Center, straight up (a page link, Settings, a notification): the Basement steps aside, no ride.
    /// `from`: the window you switched up from, whose frame Center takes (default: the Basement it replaces).
    func show(from: NSWindow? = nil) {
        hand(window, from: from ?? (!upstairs && termWindow.isVisible ? termWindow : nil))
        if !upstairs, termWindow.isVisible { stepAside(termWindow); hideFloaters() }
        upstairs = true
        greenlight.unread = 0
        tick()
        revealOnPaint(window, fluid)
        presentWindow(window)
        placeChat()
        if keysOnShow { keysOnShow = false; keysShown += 1; DispatchQueue.main.async { self.window.makeFirstResponder(self.fluid) } }  // followUp rang a workspace: j/k act on it
        scheduleSessionSave()
    }

    /// The menubar icon and ⌃⌥M: hide the window when it's in front, else bring it up.
    func toggle() {
        if NSApp.isActive && (upstairs ? window.isKeyWindow || (chatWindowLoaded && chatWindow.isKeyWindow) : termWindow.isKeyWindow) { hideLevel(orbHost) }
        else if upstairs { show() } else { basement() }
    }

    /// Hover hint as a tooltip by the cursor, at once (the native one waits ~1 s, and only while Greenlight is the front app).
    lazy var tab: NSPanel = {
        let w = NSPanel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        w.isOpaque = false
        w.backgroundColor = .clear
        w.hasShadow = true
        w.ignoresMouseEvents = true
        w.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        w.level = .popUpMenu  // over Settings and the chat's own window, like a tooltip
        w.hidesOnDeactivate = false  // a panel hides with the app by default: hovering Greenlight from another app still hints
        return w
    }()
    var hintSink: AnyCancellable?, runSink: AnyCancellable?

    /// Each window's chat has its own hover hint (its highlights read it); the cursor shows the one that spoke last. A clear counts
    /// only from that one (a late hover-exit elsewhere doesn't drop a fresh hint), and moving on drops the last one's, so its
    /// highlight goes too. While the menu's voice-shortcut prompt is up, only it shows.
    weak var hintCore: Core?
    func hint(_ text: String, from c: Core) {
        if greenlight.prompting && c !== greenlight { return }
        if text.isEmpty { if hintCore === c || hintCore == nil { showTab("") }; return }  // nil: that window has closed
        if let o = hintCore, o !== c, !o.hint.isEmpty { o.hint = "" }
        hintCore = c; showTab(text)
    }
    let hintState = HintState()
    lazy var hintHost: NSHostingView<HintTabView> = {
        let h = NSHostingView(rootView: HintTabView(state: hintState))
        h.sizingOptions = []
        return h
    }()
    func showTab(_ text: String) {
        guard !text.isEmpty else { tab.orderOut(nil); return }
        hintState.text = text
        if tab.contentView !== hintHost { tab.contentView = hintHost }
        let size = hintSize(text)
        // by the cursor; the voice-shortcut prompt (from the menu bar's menu) in the middle of the window it brought up
        let m = greenlight.prompting && window.isVisible ? NSPoint(x: window.frame.midX - size.width / 2 - 10, y: window.frame.midY) : NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(m, $0.frame, false) } ?? NSScreen.main
        tab.setFrame(hintFrame(size, mouse: m, screen: screen?.visibleFrame ?? .infinite), display: true)
        tab.orderFront(nil)
    }
    /// A hint whose control the cursor can't be on any more: the topmost window under the cursor isn't Greenlight's (it left,
    /// or another app or Space came to the front mid-hover). Never the voice-shortcut prompt: tick hides it while Greenlight's away.
    var hintStale: Bool {
        guard tab.isVisible, !greenlight.prompting else { return false }
        let p = NSEvent.mouseLocation
        var n = NSWindow.windowNumber(at: p, belowWindowWithWindowNumber: 0)
        if n == tab.windowNumber { n = NSWindow.windowNumber(at: p, belowWindowWithWindowNumber: n) }  // the cursor slid onto the hint: judge the window under it
        return !NSApp.windows.contains { $0 !== tab && $0.isVisible && $0.windowNumber == n }
    }

    func userNotificationCenter(_ c: UNUserNotificationCenter, willPresent n: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .sound])
    }

    func userNotificationCenter(_ c: UNUserNotificationCenter, didReceive r: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        DispatchQueue.main.async {
            let info = r.notification.request.content.userInfo
            if let t = r as? UNTextInputNotificationResponse, !t.userText.isEmpty {
                self.greenlight.recordPingOpen(info: info, via: "banner")
                let qid = (info["questionID"] as? String).flatMap { UUID(uuidString: $0) }
                let freeform = info["freeform"] as? Bool ?? false
                // Only outbox pings (!freeform) route inline banner replies to a matching L1 Chief; freeform replies belong to Main Chief's own conversation.
                let targetCore: Core? = {
                    guard !freeform, case let .l1(id) = self.bannerTarget(for: info, qid: qid) else { return nil }
                    return self.l1s[id]?.c
                }()
                self.greenlight.reply(to: info["text"] as? String ?? "", t.userText, questionID: qid,
                                      freeform: freeform, replyTo: targetCore)
            } else { self.bannerClicked(info) }
        }
        done()
    }

    /// Resolves which open Center window should handle a banner click or inline reply (#664).
    func bannerTarget(for info: [AnyHashable: Any], qid: UUID? = nil) -> OpenWindowScope.Target? {
        if let sid = (info["session"] as? NSNumber)?.intValue, sid > 0, l1s[sid] != nil { return .l1(sid) }
        let q = qid.flatMap { id in greenlight.questions.first { $0.id == id } }
        let ws = (info["ws"] as? [String]).flatMap { $0.isEmpty ? nil : $0 } ?? q?.targetWorkspaces
        let pingHost = (info["pingHost"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? q.map { greenlight.askedOn($0) }
        return selectBannerTarget(ws: ws, pingHost: pingHost, openWindows: openWindowScopes(), keyTarget: keyBannerTarget(),
                                  pucks: greenlight.pucks, trees: currentTrees)
    }

    /// A banner clicked (not replied to), by its userInfo: a Desk round, a Basement ping's pane, else the matching Center window's queue/inbox (#664).
    func bannerClicked(_ info: [AnyHashable: Any]) {
        greenlight.recordPingOpen(info: info, via: "banner")
        if let p = info["pane"] as? [String: Any], let wid = p["wid"] as? Int, let number = p["windowNumber"] as? Int, let id = p["pane"] as? Int {
            return toPane(wid: wid, windowNumber: number, pane: id, ws: p["ws"] as? String ?? "", session: p["session"] as? String ?? "")
        }
        let qid = (info["questionID"] as? String).flatMap { UUID(uuidString: $0) }
        if let round = info["round"] as? [String: Any] {
            let slot = round["slot"] as? String ?? ""
            let settled = greenlight.roundBannerSettled(slot: slot, settled: (round["settled"] as? NSNumber)?.intValue ?? 0)
            let picked = selectRoundTarget(openWindows: openWindowScopes(), keyTarget: keyBannerTarget()) { w in
                switch w.target {
                case .mainCenter: return greenlight.roundDecisionCount(pingsFrom: nil, scope: w.scope)
                case .l1(let id): return l1s[id]?.c.roundDecisionCount(pingsFrom: greenlight, scope: w.scope) ?? 0
                case .terminal: return 0
                }
            }
            let roundTarget: L1? = {
                if case let .l1(id) = picked { return l1s[id] }
                return nil
            }()
            openRound(settled: settled, slot: slot, in: roundTarget)
            return
        }
        if info["openChat"] as? Bool == true {
            setChat(hidden: false)
            show()
            return
        }
        let target = bannerTarget(for: info, qid: qid)
        if case let .l1(id) = target, let l = l1s[id] {
            if info["session"] as? Int == id && info["openQueue"] as? Bool != true && qid == nil {
                if l.down { l1Up(l) } else { presentWindow(l.w) }
                if l.chatHidden { setChat(l, hidden: false) }
                return
            }
            openDecisionQueue(in: l, selectKey: qid.map { "q:\($0.uuidString)" })
            return
        }
        if info["openQueue"] as? Bool == true {
            openDecisionQueue()
            return
        }
        if let qid, greenlight.waiting.contains(where: { $0.id == qid }) {
            greenlight.inboxShowAll = !greenlight.scopedWaiting.contains(where: { $0.id == qid })
            greenlight.inboxPick = qid
            greenlight.inboxOpen = true
        } else {
            greenlight.inboxOpen = !greenlight.scopedWaiting.isEmpty
        }
        show()
    }
}
