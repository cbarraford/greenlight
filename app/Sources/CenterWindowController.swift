import AppKit
import Combine
import Foundation
import SwiftUI
import WebKit

/// Unified controller for a Greenlight Center window: `id == 0` is the primary Center (`window`/`greenlight`),
/// and `id > 0` are secondary Center windows (`l1Windows`), each with its own Chief (`Core`), chat pane/pop-out
/// window, project filter (`only`), floor chrome, and dashboard sync state.
final class CenterWindowController {
    let id: Int
    var isPrimary: Bool { id == 0 }
    let core: Core
    let split = App.Split()
    let floor = FloorState()
    var sync = DashboardSyncState()
    var picked: [String] = []
    var pickOpen = false
    /// Secondary Center's Basement terminal window id (primary's is always 0).
    var tid: Int?
    /// True while a secondary Center's Basement is the active floor (for ⌘⇧T in its popped-out chat).
    var down = false
    /// Popped-out chat window, created lazily on pop-out.
    var chatWindow: NSWindow?
    var chatWindowLoaded: Bool { chatWindow != nil }

    private let defaults: UserDefaults
    private var _secondaryOnly: [String]?
    private var _window: NSWindow?
    private var windowFactory: (() -> NSWindow)?
    private var _web: WKWebView?
    private var webFactory: (() -> WKWebView)?

    /// UserDefaults key for a Center window's hidden chat pane state.
    static func chatHiddenKey(_ id: Int) -> String { id == 0 ? "chatPaneHidden" : "chatPaneHidden-\(id)" }

    /// Whether this Center window's chat pane is hidden (`chatPaneHidden` for primary, `chatPaneHidden-<id>` for secondary).
    var chatHidden: Bool {
        didSet { defaults.set(chatHidden, forKey: Self.chatHiddenKey(id)) }
    }

    /// Raw project filter pick (`nil` = all projects). Primary reads/writes `centerOnly` in UserDefaults;
    /// secondary stores its pick in memory (persisted via `l1Windows`).
    var only: [String]? {
        get {
            isPrimary ? livePick(defaults.array(forKey: "centerOnly") as? [String], known: nil) : _secondaryOnly
        }
        set {
            let normalized = livePick(newValue, known: nil)
            if isPrimary {
                defaults.set(normalized ?? [], forKey: "centerOnly")
            } else {
                _secondaryOnly = normalized
            }
        }
    }

    var windowLoaded: Bool { _window != nil }
    var loadedWindow: NSWindow? { _window }
    var window: NSWindow {
        if let w = _window { return w }
        let w = windowFactory!()
        _window = w
        return w
    }

    var webLoaded: Bool { _web != nil }
    var loadedWeb: WKWebView? { _web }
    var web: WKWebView {
        if let v = _web { return v }
        let v = webFactory!()
        _web = v
        return v
    }

    lazy var chat: NSHostingView<ChatView> = {
        let h = NSHostingView(rootView: ChatView(c: core))
        h.sizingOptions = []
        return h
    }()

    lazy var chatSlot: NSView = {
        let v = App.chatPane()
        v.isHidden = chatHidden || core.chatOut
        return v
    }()

    /// Canonical session persistence ID (`"main"` for primary, `"l1:<id>"` for secondary).
    var sessionKey: String { isPrimary ? "main" : "l1:\(id)" }
    /// Canonical session persistence ID for the popped-out chat window.
    var chatSessionKey: String { isPrimary ? "chat" : "l1:\(id):chat" }
    /// Whether the docked chat pane is active (not popped out and not hidden).
    var paneShown: Bool { !core.chatOut && !chatHidden }
    /// Minimum window size for this Center window given its current chat pane state.
    var minSize: NSSize { App.centerMinSize(pane: paneShown) }
    /// Whether this Center window's chat is currently visible on screen (docked or popped out).
    var chatShown: Bool {
        core.chatOut ? (chatWindow?.isVisible == true) : (windowLoaded && window.isVisible && !chatSlot.isHidden)
    }

    init(
        id: Int,
        core: Core,
        only: [String]? = nil,
        defaults: UserDefaults = ud,
        window: NSWindow? = nil,
        web: WKWebView? = nil,
        makeWindow: (() -> NSWindow)? = nil,
        makeWeb: (() -> WKWebView)? = nil
    ) {
        self.id = id
        self.core = core
        self.defaults = defaults
        self._secondaryOnly = id == 0 ? nil : livePick(only, known: nil)
        self.chatHidden = defaults.bool(forKey: Self.chatHiddenKey(id))
        self._window = window
        self._web = web
        self.windowFactory = makeWindow
        self.webFactory = makeWeb
    }

    /// Wires lazy window/web factories after `App` finishes initializing.
    func configureFactories(makeWindow: @escaping () -> NSWindow, makeWeb: @escaping () -> WKWebView) {
        self.windowFactory = makeWindow
        self.webFactory = makeWeb
    }

    /// Deduplicates and records lit hex names for this Center window.
    func setPicked(_ names: [String], open: Bool) {
        picked = names.reduce(into: []) { if !$0.contains($1) { $0.append($1) } }
        pickOpen = open
    }

    /// Drops hex names that vanished on refresh so a reload does not re-light them.
    func removePicked(_ gone: [String]) {
        picked.removeAll(where: gone.contains)
    }

    /// True if `w` is this Center's main window or popped-out chat window (without forcing lazy creation).
    func matches(window w: NSWindow?) -> Bool {
        guard let w else { return false }
        return (windowLoaded && _window === w) || chatWindow === w
    }

    /// True if `target` is this Center's dashboard web view (without forcing lazy creation).
    func owns(web target: WKWebView?) -> Bool {
        guard let target else { return false }
        return webLoaded && _web === target
    }
}

extension App {
    /// All active Center windows ordered by id (primary `0` first, then secondary windows).
    var allCenters: [CenterWindowController] { centers.values.sorted { $0.id < $1.id } }
    /// Secondary Center windows (`id > 0`) ordered by id.
    var secondaryCenters: [CenterWindowController] { centers.values.filter { !$0.isPrimary }.sorted { $0.id < $1.id } }

    /// The Center controller that owns dashboard webview `web` (detached views belong to primary).
    func center(for web: WKWebView?) -> CenterWindowController {
        guard let web else { return primaryCenter }
        return secondaryCenters.first { $0.owns(web: web) } ?? primaryCenter
    }

    /// Secondary Center controller for `web`, or `nil` for primary / detached views.
    func l1(_ web: WKWebView?) -> CenterWindowController? {
        guard let web else { return nil }
        return secondaryCenters.first { $0.owns(web: web) }
    }

    /// Center controller whose main window is `w`, or `nil`.
    func center(of w: NSWindow?) -> CenterWindowController? {
        guard let w else { return nil }
        if primaryCenter.windowLoaded && primaryCenter.loadedWindow === w { return primaryCenter }
        return secondaryCenters.first { $0.loadedWindow === w }
    }

    /// Secondary Center controller whose main window is `w`, or `nil`.
    func l1(of w: NSWindow?) -> CenterWindowController? {
        guard let w else { return nil }
        return secondaryCenters.first { $0.loadedWindow === w }
    }

    /// The secondary Center window `k` is, or whose popped-out chat `k` is; `nil` for any other window.
    func centerL1(_ k: NSWindow?) -> CenterWindowController? {
        guard let k else { return nil }
        return secondaryCenters.first { $0.matches(window: k) }
    }

    /// The Center controller `k` belongs to (its main window, its popped-out chat, or a primary detached view),
    /// along with `k` (or the Center's window for a secondary popped-out chat). `nil` for non-Center windows.
    func centerContext(for k: NSWindow?) -> (center: CenterWindowController, window: NSWindow)? {
        guard let k else { return nil }
        if primaryCenter.matches(window: k) || viewWindows.values.contains(k) {
            return (primaryCenter, k)
        }
        return centerL1(k).map { ($0, $0.window) }
    }

    /// All dashboard web views belonging to `center` (primary includes detached view windows).
    func centerWebs(for center: CenterWindowController) -> [WKWebView] {
        center.isPrimary ? mainWebs : [center.web]
    }

    /// Runway and Center share a window: moves `center`'s page to `f` when it's one of the two. False: a floor below, another window's.
    @discardableResult func pageFloor(_ f: String, of center: CenterWindowController) -> Bool {
        guard f == "runway" || f == "greenlight" else { return false }
        center.web.dashboardJS.floor(f)
        return true
    }

    /// Builds the primary Center window (`id == 0`) lazily on first access.
    func makePrimaryWindow() -> NSWindow {
        let c = primaryCenter
        let w = CenterWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
        w.title = greenlight.name
        w.backgroundColor = dsDynamic { DS.Palette.bgCanvas }  // §10.1: the canvas, never black
        w.titleVisibility = .hidden  // the floor bar says Center; the title stays for the Window menu and Mission Control
        w.isReleasedWhenClosed = false  // the close button hides it; the menubar icon, Dock or ⌃⌥M bring it back
        w.minSize = centerMinSize
        w.animationBehavior = greenlight.rideTime > 0 ? .default : .none
        c.floor.at = "greenlight"; syncL1()
        let go: (String) -> Void = { [unowned self] f in  // down from Greenlight: the Basement or the Pipe
            if pageFloor(f, of: primaryCenter) { return }
            floorDown(f, from: fluid); down(from: window)
        }  // fluid: the Basement follows it even when it's hidden (upstairs false)
        floorGo[ObjectIdentifier(w)] = (c.floor, go)
        floorBar(w, Floors(s: c.floor, look: greenlight.chromeLook, pick: { [unowned self] in l1Pick() }, go: go))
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
        c.split.isVertical = true
        c.split.dividerStyle = .thin
        c.split.delegate = self
        c.split.addArrangedSubview(root)
        c.split.addArrangedSubview(c.chatSlot)
        c.split.setHoldingPriority(.defaultLow, forSubviewAt: 0)  // a window resize goes to the dashboard
        c.split.setHoldingPriority(.defaultLow + 1, forSubviewAt: 1)
        for (v, wd, pr) in [(root, 480, NSLayoutConstraint.Priority.defaultHigh + 1), (c.chatSlot, 320, .defaultHigh)] as [(NSView, CGFloat, NSLayoutConstraint.Priority)] {
            let k = v.widthAnchor.constraint(greaterThanOrEqualToConstant: wd); k.priority = pr; k.isActive = true  // a window too narrow for both: the chat gives
        }
        w.contentView = c.split
        c.split.layoutSubtreeIfNeeded()
        c.split.setPosition(c.split.bounds.width - 440, ofDividerAt: 0)
        if !uitest { c.split.autosaveName = "chatSplit" }  // restores a dragged divider over the default; AppKit keeps it where --uitest's ud can't remove it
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
        return w
    }

    // MARK: Unified chat pane / pop-out management

    func ensureChatWindow(for center: CenterWindowController) -> NSWindow {
        if let w = center.chatWindow { return w }
        let title = center.isPrimary ? greenlight.name : l1Title(center.floor.project)
        let frame = center.isPrimary ? "chat" : l1FrameName(center.id, "chat")
        let w = makeChatWindow(title, frame: frame)
        center.chatWindow = w
        return w
    }

    func toggleChat(in center: CenterWindowController? = nil, active: Bool = true) {
        if Date().timeIntervalSince(lastToggle) < 0.3 { return }
        lastToggle = Date()
        let target = center ?? primaryCenter
        let hide = target.chatShown && active
        setChat(target, hidden: hide)
        if !hide { NSApp.activate(ignoringOtherApps: true) }
    }

    func setChat(_ center: CenterWindowController, hidden: Bool) {
        if !center.core.prompting { center.core.hint = "" }  // a hovered control going away sends no hover-exit
        center.chatHidden = hidden
        if center.isPrimary && !hidden { greenlight.inboxOpen = false }  // asking for the chat closes the inbox
        placeChat(center)
        dashStream.syncWebPausedStates()
    }

    func setChat(hidden: Bool) { setChat(primaryCenter, hidden: hidden) }

    func popChat(_ center: CenterWindowController, out: Bool) {
        if !center.core.prompting { center.core.hint = "" }  // the pop knob moves out from under the cursor: no hover-exit comes
        center.core.chatOut = out
        if !out { center.chatWindow?.orderOut(nil) }
        center.chatHidden = false
        placeChat(center)
        if !out { center.window.makeKeyAndOrderFront(nil) }  // back on its window's right wall
    }

    func popChat(out: Bool) { popChat(primaryCenter, out: out) }

    /// Puts `center`'s chat view where it belongs: docked in its right pane or in its popped-out window; hidden while `chatHidden`.
    func placeChat(_ center: CenterWindowController, present: Bool = true) {
        let out = center.core.chatOut
        let home = out ? ensureChatWindow(for: center).contentView! : center.chatSlot
        if center.chat.superview !== home { App.dock(center.chat, in: home) }
        let pane = center.paneShown
        let minSz = center.minSize
        center.window.minSize = minSz
        if center.isPrimary { termWins[0]?.minSize = minSz }  // one size for every floor: the Basement's can't go below Center's
        if pane {
            App.widen(center.window, to: App.paneMinWidth, display: center.window.isVisible)
            if center.isPrimary { termWins[0].map { App.widen($0, to: App.paneMinWidth, display: $0.isVisible) } }
        }
        if center.chatSlot.isHidden == pane {
            center.chatSlot.isHidden = !pane
            center.split.adjustSubviews(); center.split.layoutSubtreeIfNeeded()
        }
        if pane && center.chatSlot.frame.width < 320 { App.defaultDivider(center.split) }  // a restored collapse comes back a sliver
        if out && !center.chatHidden {
            if present { ensureChatWindow(for: center).makeKeyAndOrderFront(nil) }
        } else if out {
            center.chatWindow?.orderOut(nil)
        }
        if !center.chatHidden { center.core.missed = 0 }
        tick()  // the dashboard's chat toggle
        scheduleSessionSave()
    }

    func placeChat(present: Bool = true) { placeChat(primaryCenter, present: present) }

    // MARK: Unified Center project picks, paths & sync

    func pick(_ names: [String], open: Bool = false) {
        primaryCenter.setPicked(names, open: open)
        webs.forEach(pushPicks)
    }

    func pushPicks(_ web: WKWebView) {
        let c = center(for: web)
        web.dashboardJS.pick(c.picked, open: c.pickOpen)
    }

    /// A Greenlight Center window's pick (primary or secondary), changed: that window and its Chief, never another window.
    func setPick(_ only: [String]?, in center: CenterWindowController? = nil) {
        let target = center ?? primaryCenter
        let old = livePick(target.only, known: nil), normalized = livePick(only, known: nil)  // none ticked is all: never stored empty
        target.only = normalized
        if !target.isPrimary { saveL1s() }
        syncL1(); syncDashPaths()
        invalidateScopedSurfaces()
        guard normalized != old else { return }
        let list = effectiveProjList()
        let hostTarget = resolveProjectHost(only: live(normalized) ?? normalized, projList: list, savedProjects: savedProjects, repoHosts: repoHosts)
        target.core.switchProject(to: hostTarget, label: projectChip(only: normalized, projList: list, projectsLoaded: true).text)
        ensureLocalDashIfNeeded()
    }

    func canShowDash(for web: WKWebView) -> Bool {
        canShowDashboard(only: center(for: web).only, projectsLoaded: projectsLoaded)
    }

    func pushPaths(to web: WKWebView) {
        let o = live(center(for: web).only)
        web.dashboardJS.paths(paths: sel(o, "paths"), repos: sel(o, "repos"), dirs: sel(o, "dirs"))
    }

    func syncDashPaths() {
        let json = { (v: [String]?) in v.flatMap { try? JSONSerialization.data(withJSONObject: $0) }.flatMap { String(data: $0, encoding: .utf8) } ?? "null" }
        for c in allCenters {
            let o = live(c.only)
            let key = "\(json(sel(o, "paths"))), \(json(sel(o, "repos"))), \(json(sel(o, "dirs")))"
            let changed = c.sync.repos != key
            if changed { c.sync.repos = key }
            for web in centerWebs(for: c) {
                let id = ObjectIdentifier(web)
                if waitingDash.contains(id), canShowDash(for: web) {
                    waitingDash.remove(id); readyDash.insert(id)
                    pushPaths(to: web)
                    dashStream.replayInitialBoard(to: web)
                } else if changed, readyDash.contains(id) {
                    pushPaths(to: web)
                }
            }
        }
    }

    func l1Title(_ project: String) -> String { project.isEmpty ? greenlight.name : "\(greenlight.name) · \(project)" }

    func syncL1() {
        for c in allCenters {
            let chip = projectChip(only: c.only, projList: projList, projectsLoaded: projectsLoaded)
            if c.floor.project != chip.text { c.floor.project = chip.text }
            if c.floor.colors != chip.colors { c.floor.colors = chip.colors }
        }
    }

    /// Open projects, for Center window `center` (default: primary), shown in `web` when that's one of the main one's detached views.
    func l1Pick(here: Bool = true, in center: CenterWindowController? = nil, on web: WKWebView? = nil) {
        let target = center ?? primaryCenter
        let shownList = projectsLoaded ? projList : buildProjectList(saved: savedProjects, trees: [], dark: isDark, fallback: true)
        let o = live(target.only)
        let view = target.isPrimary ? web.flatMap { w in viewWindows.values.contains { $0.contentView === w } ? w : nil } : nil
        if target.isPrimary, view == nil, !window.isVisible { frontMain() }  // the main window, closed: up again, or its dialog opens unseen
        (target.isPrimary ? (view ?? fluid) : target.web).dashboardJS.pickProjects(shownList, only: o, here: here)
    }

    // MARK: Secondary Greenlight Center windows (id > 0)

    static func serializeL1Window(id: Int, only: [String]?, core: Core) -> [String: Any] {
        var entry: [String: Any] = ["id": id, "localNextTab": core.localNextTab, "activeTab": core.activeTabID]
        if let only { entry["only"] = only }
        if let data = try? JSONEncoder().encode(core.tabs), let raw = String(data: data, encoding: .utf8) {
            entry["tabs"] = raw
        }
        return entry
    }

    static func applySavedL1Tabs(from d: [String: Any], to core: Core) {
        guard let rawTabs = d["tabs"] as? String, let data = rawTabs.data(using: .utf8),
              let decoded = try? JSONDecoder().decode([ChatTabInfo].self, from: data), !decoded.isEmpty else { return }
        let nextN = d["localNextTab"] as? Int ?? 1
        core.restoreSecondaryTabs(decoded, nextTab: nextN, active: d["activeTab"] as? String)
    }

    func saveL1s() {
        ud.set(secondaryCenters.map { Self.serializeL1Window(id: $0.id, only: $0.only, core: $0.core) }, forKey: "l1Windows")
    }

    /// Its Chief's scope: its projects, the whole time it's open (it's a window: it closes rather than hides).
    func scope(_ only: [String]?) -> String? {
        let o = live(only)
        return windowScope(paths: sel(o, "paths"), repos: sel(o, "repos"), shown: true)
    }

    @discardableResult
    func makeL1(_ id: Int, only: [String]?, from: NSWindow? = nil, present: Bool = true) -> CenterWindowController {
        let w = CenterWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
        w.backgroundColor = dsDynamic { DS.Palette.bgCanvas }; w.titleVisibility = .hidden; w.isReleasedWhenClosed = false
        w.minSize = NSSize(width: App.paneMinWidth, height: 520); w.delegate = self
        let c = Core(session: id)
        let l = CenterWindowController(id: id, core: c, only: only, window: w, web: makeWeb())
        c.serverConnected = greenlight.serverConnected
        c.syncChatHost(resolveProjectHost(only: live(only) ?? only, projList: effectiveProjList(), savedProjects: savedProjects, repoHosts: repoHosts))
        ensureLocalDashIfNeeded()
        c.$hint.receive(on: RunLoop.main).sink { [weak self, weak c] t in if let self, let c { self.hint(t, from: c) } }.store(in: &c.subs)  // its hover hints, by the cursor too
        c.scope = { [weak self, weak l] in l.flatMap { self?.scope($0.only) } }
        c.visibleScopes = { [weak self] in self?.openWindowScopes().map(\.scope) ?? [.all] }
        c.ownScope = { [weak self, weak l] in guard let self, let l else { return .all }; return self.projectScope(for: l.only) }
        c.treesProvider = { [weak self] in self?.currentTrees ?? [] }
        c.scopeReady = { [weak self] in self?.isScopeReady ?? true }
        c.onActive = { [weak self] in self?.noteCheckInAction() }
        c.onAnswer = { [weak self, weak l] q, text, state, why in
            guard let self, let l else { return }
            self.syncQuestionsUI()
            l.web.dashboardJS.answerState(l.core.answerPayload(q, text, state, why))
        }
        c.onQuestionsChanged = { [weak self] in self?.syncQuestionsUI() }
        c.onSecondaryTabsChanged = { [weak self] in self?.saveL1s() }
        c.popoverShown = { [weak l] in NSApp.isActive && l?.chatShown == true }  // as the main chat's: on screen while you're in the app is seen
        c.popChat = { [weak self, weak l] out in if let l { self?.popChat(l, out: out) } }
        c.light = { [weak self, weak l] names, open in
            guard let self, let l else { return }
            l.setPicked(names, open: open)
            self.pushPicks(l.web)
        }
        c.openPage = { [weak l] name in
            guard isValidWorkspaceName(name) else { return }
            l?.web.dashboardJS.openPage(name)
        }
        let downHere: (String) -> Void = { [weak self, weak w] p in self?.toWorkspace(p, from: w) }  // up comes back to this window, as its floor bar
        c.openBasement = downHere; c.openConsole = { [weak self, weak w] p in self?.toConsole(p, from: w) }  // its voice stage's board links (the canvas draws no board), and its Chief's [console: …]
        c.basementUI = { [weak self, weak w] q, done in self?.chiefUI(q, from: w, done: done) }
        c.dockWorkspace = { [weak l] name in
            guard isValidWorkspaceName(name) else { return }
            l?.web.dashboardJS.dock(name)
        }
        c.board = { [weak l] in l?.loadedWeb?.dashboardJS }
        c.unattach = { [weak l] key in
            l?.web.dashboardJS.undock(key)
        }
        l.floor.at = "greenlight"
        let go: (String) -> Void = { [unowned self] f in  // down to its own Basement or Pipe (issue 450); ponytail: a cut, the ride is the main window's
            if let l = centers[id], !pageFloor(f, of: l) { l1Down(l, to: f) }
        }
        floorGo[ObjectIdentifier(w)] = (l.floor, go)
        floorBar(w, Floors(s: l.floor, look: greenlight.chromeLook, pick: { [weak self, weak l] in if let l { self?.l1Pick(in: l) } }, go: go))
        centers[id] = l; syncL1(); invalidateScopedSurfaces()
        let sp = l.split
        sp.isVertical = true; sp.dividerStyle = .thin; sp.delegate = self
        l.chatSlot.isHidden = l.chatHidden || c.chatOut
        sp.addArrangedSubview(l.web); sp.addArrangedSubview(l.chatSlot)
        sp.setHoldingPriority(.defaultLow, forSubviewAt: 0); sp.setHoldingPriority(.defaultLow + 1, forSubviewAt: 1)
        for (v, wd, pr) in [(l.web, 480, NSLayoutConstraint.Priority.defaultHigh + 1), (l.chatSlot, 320, .defaultHigh)] as [(NSView, CGFloat, NSLayoutConstraint.Priority)] {
            let k = v.widthAnchor.constraint(greaterThanOrEqualToConstant: wd); k.priority = pr; k.isActive = true
        }
        w.contentView = sp
        let saved = savedAppKitFrame(l1FrameName(id))  // AppKit's, never --uitest's ud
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
        let id = max(ud.integer(forKey: "l1Next"), (secondaryCenters.map(\.id).max() ?? 0) + 1)
        ud.set(id + 1, forKey: "l1Next")
        let l = makeL1(id, only: only, from: from)
        saveL1s()
        revealOnPaint(l.window, l.web)
        presentWindow(l.window)
        scheduleSessionSave()
    }

    func reopenL1s() {
        guard !selftest else { return }  // not your windows and their chat-<n>
        let saved = ud.array(forKey: "l1Windows") as? [[String: Any]] ?? []
        for d in saved {
            if let id = d["id"] as? Int, id > 0 {
                let l = makeL1(id, only: livePick(d["only"] as? [String], known: nil))
                Self.applySavedL1Tabs(from: d, to: l.core)
                revealOnPaint(l.window, l.web)
                l.window.orderFront(nil)
            }
        }
    }

    /// The close button: its conversation goes, with its transcript and its open questions in the decision record (chat.py new).
    func closeL1(_ l: CenterWindowController) {
        guard !l.isPrimary else { return }
        l.core.closed = true
        l.core.abandonPendingAnswers(reason: "window closed before sending")
        l.core.queue = []; if let p = l.core.proc, p.isRunning { p.terminate() }; l.core.proc = nil; l.core.run = nil  // its turn's late result writes nothing (onExit checks run)
        if !l.core.voice.idle { l.core.voice.stopAll() }
        l.core.recorder?.stop(); l.core.recorder.map { try? FileManager.default.removeItem(at: $0.url) }; l.core.recorder = nil; l.core.recording = nil
        l.core.cancelPlans()
        for work in l.core.launchWorks.values { work.cancel() }
        l.core.launchWorks.removeAll(); l.core.toastListeners.removeAll()
        l.core.closeAllSecondaryTabs()
        let h = l.core.chatHost, p = hostPaths(for: h)
        ssh("\(l.core.chief(on: h)) stop; \(l.core.chief(on: h)) new; cd \(shellPath(p.home)) && rm -rf chat-\(l.id)", on: h)
        if h != host {
            ssh("\(l.core.chief(on: host)) stop; \(l.core.chief(on: host)) new; cd \(shellPath(greenlightHome)) && rm -rf chat-\(l.id)", on: host)
        }
        [l.core.transcriptFile, l.core.questionsURL].forEach { try? FileManager.default.removeItem(at: $0) }
        l.core.cancelPendingDraftAndScrollSaves()
        [l.core.meterKeys.context, l.core.meterKeys.window, l.core.pendingKey, l.core.lostKey, l.core.pendingTurnsKey, l.core.lostTurnsKey, l.core.draftKey, l.core.scrollKey].forEach { ud.removeObject(forKey: $0) }
        let wid = ObjectIdentifier(l.web); readyDash.remove(wid); waitingDash.remove(wid); paintedWebs.remove(wid)  // a freed view's id comes back
        l.web.configuration.userContentController.removeScriptMessageHandler(forName: "mc")  // it retains self
        if hintCore === l.core { hintCore = nil; showTab("") }  // closed mid-hover: its hover-exit won't come
        dropShare(l.window); floorGo[ObjectIdentifier(l.window)] = nil
        preZoomFrames[ObjectIdentifier(l.window)] = nil; preFullScreen[ObjectIdentifier(l.window)] = nil
        l.core.subs.removeAll(); centers[l.id] = nil; saveL1s()
        l.window.setFrameAutosaveName(""); NSWindow.removeFrame(usingName: l1FrameName(l.id))
        l.split.autosaveName = nil; ud.removeObject(forKey: "NSSplitView Subview Frames \(l1FrameName(l.id, "chatSplit"))")
        if let cw = l.chatWindow {
            preZoomFrames[ObjectIdentifier(cw)] = nil; preFullScreen[ObjectIdentifier(cw)] = nil
            cw.delegate = nil; cw.orderOut(nil); cw.setFrameAutosaveName(""); l.chatWindow = nil
        }
        NSWindow.removeFrame(usingName: l1FrameName(l.id, "chat"))
        [CenterWindowController.chatHiddenKey(l.id), Core.chatOutKey(l.id)].forEach { ud.removeObject(forKey: $0) }
        removeDashState(key: l.sessionKey)
        closeL1Basement(l)
        invalidateScopedSurfaces()
        scheduleSessionSave()
    }

    // MARK: A secondary Center's own Basement (issue 450): its floors are its own, the main window's are never touched

    /// Its Basement: a terminal window that opens on its projects, then keeps a pick of its own (as the main window's does), remembered
    /// in termWindows under its id so a relaunch reattaches its tabs. Made on its first trip down; `f` the floor it opens on (nil: Settings').
    func l1Basement(_ l: CenterWindowController, floor f: String?, ws: (path: String, resume: [String: String])? = nil) -> (w: NSWindow, tid: Int) {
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
        w.minSize = l.window.minSize  // one size for both floors, as the main window's
        return (w, tid)
    }

    /// The secondary Center whose Basement or popped-out chat window `k` is, or `k` itself: its floors are the ones ⌘⇧T / ⌘⇧G switch.
    func l1Owning(_ k: NSWindow?) -> CenterWindowController? { basementOwner(termWins.first { $0.value === k }?.key) ?? centerL1(k) }

    /// The secondary Center whose Basement terminal window `wid` is, if it is one.
    func basementOwner(_ wid: Int?) -> CenterWindowController? { wid.flatMap { t in secondaryCenters.first { $0.tid == t } } }

    /// Down from a secondary Center to its own Basement, which takes its frame while it steps aside.
    func l1Down(_ l: CenterWindowController, to f: String? = "basement", ws: (path: String, resume: [String: String])? = nil, follow: Bool = true) {
        let existed = l.tid.flatMap { termWins[$0] } != nil
        let claimsBefore = standbyTermClaims
        let (w, tid) = l1Basement(l, floor: f, ws: ws), web = w.contentView as? WKWebView
        let bootedNow = !existed && standbyTermClaims != claimsBefore
        l.down = true
        if !bootedNow {
            if let f { pendingFloor[tid] = f }
            if let ws { pendingTermLaunch[tid] = ws }
            web?.terminalJS.openAndCheckRestored(floor: f ?? NSNull(), collapsed: !w.isVisible, path: ws?.path ?? NSNull(), resume: ws?.resume ?? [:]) { [weak self] r, _ in
                guard let n = r as? Int, n > 0, let self else { return }
                if n == 2 { pendingFloor[tid] = nil }
                if ws != nil { pendingTermLaunch[tid] = nil }  // the page has it
            }
        }
        if follow, ws == nil { followDown(l.web, into: web) }
        if l.window.isVisible { hand(w, from: l.window); stepAside(l.window) }  // already down (its Chief's [console:]): the Basement keeps its own frame
        if Date().timeIntervalSince(treesFreshAt) > 5 { pushTrees() }  // the sidebar as Center has it, as basement()
        if let web { revealOnPaint(w, web) }
        presentWindow(w)
        if !uitest { web?.terminalJS.focus() }
        dashStream.syncWebVisibility()
        scheduleSessionSave()
    }

    /// Up from a secondary Center's Basement to that Center, which takes its frame and rings the workspace of the tab you were on (followUp).
    func l1Up(_ l: CenterWindowController) {
        l.down = false
        guard let t = l.tid, let w = termWins[t], w.isVisible else { presentWindow(l.window); dashStream.syncWebVisibility(); scheduleSessionSave(); return }  // already up
        followUp(w.contentView as? WKWebView, into: l.web)
        hand(l.window, from: w); stepAside(w)
        presentWindow(l.window)
        dashStream.syncWebVisibility()
        scheduleSessionSave()
    }

    /// Its Basement goes with it, its shells too (as a New window's close button), forgotten at once.
    func closeL1Basement(_ l: CenterWindowController) {
        let saved = ud.array(forKey: "termWindows") as? [[String: Any]] ?? []
        ud.set(saved.filter { $0["l1"] as? Int != l.id }, forKey: "termWindows")
        if let t = l.tid, termWins[t] != nil { return closeTermWindow(t) }
        for d in saved where d["l1"] as? Int == l.id {
            guard let t = d["id"] as? Int else { continue }
            App.layoutPanes(try? Data(contentsOf: termState(t))).forEach { endSession($0, wid: t) }
            try? FileManager.default.removeItem(at: termState(t))
        }
    }
}
