import AppKit
import Foundation
import WebKit

/// Deterministic offline unit tests for unified `CenterWindowController` (primary `id == 0` vs secondary `L1` windows),
/// sync state isolation, UserDefaults persistence, and `App.centers` lookup helpers.
func runCenterWindowUnitTests(check: (String, Bool) -> Void) {
    let suite = "dev.greenlight.unittest.center.\(ProcessInfo.processInfo.processIdentifier)"
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    defer { defaults.removePersistentDomain(forName: suite) }

    // 1. Primary (id == 0) vs Secondary (id > 0) identity, session keys, and chatHidden persistence keys.
    do {
        let primary = CenterWindowController(id: 0, core: Core(session: -9100), defaults: defaults)
        let secondary = CenterWindowController(id: 3, core: Core(session: -9103), only: ["pauth", "pmetrics"], defaults: defaults)
        check("CenterWindowController: primary id == 0 vs secondary id > 0 metadata & keys",
              primary.isPrimary && !secondary.isPrimary
              && primary.sessionKey == "main" && secondary.sessionKey == "l1:3"
              && primary.chatSessionKey == "chat" && secondary.chatSessionKey == "l1:3:chat"
              && CenterWindowController.chatHiddenKey(0) == "chatPaneHidden"
              && CenterWindowController.chatHiddenKey(3) == "chatPaneHidden-3")
        check("CenterWindowController: lazy window & web stay unloaded until accessed",
              !primary.windowLoaded && primary.loadedWindow == nil
              && !primary.webLoaded && primary.loadedWeb == nil
              && !primary.chatWindowLoaded && !primary.chatShown)
    }

    // 2. Project filter (`only`) isolation: primary backs onto `centerOnly` in defaults, secondary stays independent.
    do {
        defaults.removeObject(forKey: "centerOnly")
        let primary = CenterWindowController(id: 0, core: Core(session: -9101), defaults: defaults)
        let secondary = CenterWindowController(id: 2, core: Core(session: -9102), only: ["pmetrics"], defaults: defaults)
        let initiallyAll = primary.only == nil && secondary.only == ["pmetrics"]
        primary.only = ["pauth"]
        let primaryPersisted = primary.only == ["pauth"]
            && (defaults.array(forKey: "centerOnly") as? [String]) == ["pauth"]
            && secondary.only == ["pmetrics"]
        secondary.only = ["pbilling"]
        let secondaryIndependent = secondary.only == ["pbilling"]
            && primary.only == ["pauth"]
            && (defaults.array(forKey: "centerOnly") as? [String]) == ["pauth"]
        primary.only = []  // empty array normalizes to nil (All projects) and writes [] to defaults
        let normalizedAll = primary.only == nil && (defaults.array(forKey: "centerOnly") as? [String]) == []
        secondary.only = []
        let secondaryAll = secondary.only == nil
        check("CenterWindowController: primary `only` persists in centerOnly while secondary stays independent",
              initiallyAll && primaryPersisted && secondaryIndependent && normalizedAll && secondaryAll)
    }

    // 3. chatHidden persistence, paneShown, and minSize calculations.
    do {
        defaults.set(false, forKey: CenterWindowController.chatHiddenKey(0))
        defaults.set(true, forKey: CenterWindowController.chatHiddenKey(4))
        let primary = CenterWindowController(id: 0, core: Core(session: -9104), defaults: defaults)
        let secondary = CenterWindowController(id: 4, core: Core(session: -9105), defaults: defaults)
        primary.core.chatOut = false
        secondary.core.chatOut = false
        let initialOk = !primary.chatHidden && primary.paneShown && primary.minSize.width == App.paneMinWidth
            && secondary.chatHidden && !secondary.paneShown && secondary.minSize.width == 480
        primary.chatHidden = true
        secondary.chatHidden = false
        let toggledOk = defaults.bool(forKey: "chatPaneHidden") == true
            && defaults.bool(forKey: "chatPaneHidden-4") == false
            && !primary.paneShown && primary.minSize.width == 480
            && secondary.paneShown && secondary.minSize.width == App.paneMinWidth
        check("CenterWindowController: chatHidden persists per-id and drives paneShown & minSize",
              initialOk && toggledOk)
    }

    // 4. Picked hex deduplication/removal and DashboardSyncState isolation.
    do {
        let primary = CenterWindowController(id: 0, core: Core(session: -9106), defaults: defaults)
        let secondary = CenterWindowController(id: 5, core: Core(session: -9107), defaults: defaults)
        primary.setPicked(["ws-a", "ws-b", "ws-a"], open: true)
        secondary.setPicked(["ws-c"], open: false)
        primary.removePicked(["ws-a"])
        primary.sync.decisions = "d0"; primary.sync.decisionsSig = "s0"; primary.sync.repos = "r0"
        secondary.sync.decisions = "d5"; secondary.sync.decisionsSig = "s5"; secondary.sync.repos = "r5"
        secondary.sync.invalidateDecisions()
        let syncIsolated = primary.sync.decisions == "d0" && primary.sync.decisionsSig == "s0"
            && secondary.sync.decisions.isEmpty && secondary.sync.decisionsSig.isEmpty
            && secondary.sync.repos == "r5"
        secondary.sync.reset()
        let resetIsolated = secondary.sync.repos.isEmpty && primary.sync.repos == "r0"
        check("CenterWindowController: picked hexes and DashboardSyncState are isolated per window",
              primary.picked == ["ws-b"] && primary.pickOpen && secondary.picked == ["ws-c"] && !secondary.pickOpen
              && syncIsolated && resetIsolated)
    }

    // 5. App.centers registry, ordering, lookup, and forwarding accessors without forcing lazy primary window creation.
    do {
        let app = App()
        let primaryRegistered = app.centers[0] === app.primaryCenter
            && app.allCenters.map(\.id) == [0]
            && app.secondaryCenters.isEmpty
            && app.greenlight === app.primaryCenter.core
            && app.l1Floor === app.primaryCenter.floor
            && !app.windowLoaded
        let w2 = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 800, height: 600), styleMask: [.titled], backing: .buffered, defer: false)
        let w5 = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 800, height: 600), styleMask: [.titled], backing: .buffered, defer: false)
        let chatWin5 = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 600), styleMask: [.titled], backing: .buffered, defer: false)
        let web2 = WKWebView(frame: .zero)
        let web5 = WKWebView(frame: .zero)
        let c2 = CenterWindowController(id: 2, core: Core(session: -9108), only: ["pauth"], defaults: defaults, window: w2, web: web2)
        let c5 = CenterWindowController(id: 5, core: Core(session: -9109), only: nil, defaults: defaults, window: w5, web: web5)
        c5.chatWindow = chatWin5
        c5.tid = 11
        app.centers[5] = c5
        app.centers[2] = c2

        let ordered = app.allCenters.map(\.id) == [0, 2, 5] && app.secondaryCenters.map(\.id) == [2, 5]
        let lookups = app.center(for: web2) === c2
            && app.l1(web2) === c2
            && app.center(for: nil) === app.primaryCenter
            && app.l1(nil) == nil
            && app.center(of: w2) === c2
            && app.l1(of: w5) === c5
            && app.centerL1(w5) === c5
            && app.centerL1(chatWin5) === c5
            && app.centerContext(for: chatWin5)?.center === c5
            && app.centerContext(for: chatWin5)?.window === w5
            && app.basementOwner(11) === c5
            && app.basementOwner(99) == nil
            && !app.windowLoaded  // lookups must not trigger lazy primary window creation

        app.dashSync.bell = "b1"
        let syncForward = app.primaryCenter.sync.bell == "b1" && app.pushedBell == "b1"
        app.invalidateScopedSurfaces()
        let invalidated = app.primaryCenter.sync.bell.isEmpty && app.primaryCenter.sync.decisions.isEmpty

        check("App.centers: unified registry ordering, lookup, and forwarding accessors",
              primaryRegistered && ordered && lookups && syncForward && invalidated)

        // 6. Cross-window retirement: forwardResolveRecord retires secondary Center open questions and refreshes both bell and decisions sync state.
        var qPrimary = Question(text: "Ship release?", options: ["Ship", "Hold"], ping: true)
        qPrimary.record = "rec-ship-1"
        app.greenlight.questions = [qPrimary]
        var qSec = Question(text: "Fix verifiers?", options: ["Yes", "No"], ping: false)
        qSec.decisionID = "dec-ver-1"
        c2.core.questions = [qSec]
        app.syncQuestionsUI()
        let beforeBell = app.primaryCenter.sync.bell
        let beforeC2Decisions = c2.sync.decisions
        let hadBefore = beforeBell.hasPrefix("1, ") && beforeC2Decisions.contains("Fix verifiers?") && beforeC2Decisions.contains("Ship release?")

        app.forwardResolveRecord("dec-ver-1", from: "", answer: "Yes", reason: "", dismissed: false, superseded: false)
        let secRetired = c2.core.waiting.isEmpty && c2.core.questions.first?.answer == "Yes"
        let secDecisionCleared = !c2.sync.decisions.contains("Fix verifiers?") && c2.sync.decisions.contains("Ship release?")

        _ = app.greenlight.retireRecord("rec-ship-1", on: "", answer: "Ship", reason: "", dismissed: false, superseded: false)
        app.syncQuestionsUI()
        let primaryClearedBoth = app.primaryCenter.sync.bell.hasPrefix("0, ")
            && !app.primaryCenter.sync.decisions.contains("Ship release?")
            && !c2.sync.decisions.contains("Ship release?")

        check("App: forwardResolveRecord and syncQuestionsUI retire open questions across primary and secondary Centers",
              hadBefore && secRetired && secDecisionCleared && primaryClearedBoth)
    }

    // 6. CenterWeb / CenterWindow symmetric key handoff: resignFirstResponder emits window.keysLeft (and blocks
    // re-entry while leaving > 0), and becomeFirstResponder emits window.keysBack even in a non-key window.
    do {
        let savedJS = callJSObserver
        var calls = [String]()
        let w = App.CenterWindow(contentRect: NSRect(x: 0, y: 0, width: 640, height: 400),
                                 styleMask: [.titled], backing: .buffered, defer: false)
        let web = App.CenterWeb(frame: NSRect(x: 0, y: 0, width: 320, height: 400), configuration: WKWebViewConfiguration())
        let tf = NSTextField(frame: NSRect(x: 320, y: 0, width: 320, height: 400))
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 640, height: 400))
        root.addSubview(web)
        root.addSubview(tf)
        w.contentView = root
        callJSObserver = { target, fn, _ in if target === web { calls.append(fn) } }
        defer { callJSObserver = savedJS }

        let initialWeb = w.makeFirstResponder(web)
        let enteredBack = calls == ["window.keysBack"]
        let movedToComposer = w.makeFirstResponder(tf)
        let leftQueued = calls == ["window.keysBack", "window.keysLeft"] && web.leaving == 1
        let blockedWhileLeaving = !w.makeFirstResponder(web) && calls.count == 2
        web.resetLeaving()
        let returnedToWeb = w.makeFirstResponder(web)
        let backAfterReturn = calls == ["window.keysBack", "window.keysLeft", "window.keysBack"] && web.leaving == 0

        // During a mouse-down in CenterWindow, becomeFirstResponder defers keysBack to the next main-queue turn so
        // mouseDown reaches WebKit before keysBack() can fan open a stack over the click target.
        w.alphaValue = 0
        w.orderBack(nil)
        defer { w.orderOut(nil) }
        _ = w.makeFirstResponder(tf)
        web.resetLeaving()
        calls.removeAll()
        var duringClickCalls: [String]?
        let clickTarget = ClickProbeView(frame: NSRect(x: 0, y: 0, width: 320, height: 400)) { [weak w, weak web] in
            if let w, let web { _ = w.makeFirstResponder(web) }
            duringClickCalls = calls
        }
        defer { clickTarget.onDown = {} }
        root.addSubview(clickTarget)
        if let down = NSEvent.mouseEvent(with: .leftMouseDown, location: NSPoint(x: 50, y: 50), modifierFlags: [],
                                         timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: w.windowNumber,
                                         context: nil, eventNumber: 1, clickCount: 1, pressure: 1) {
            w.sendEvent(down)
        }
        let deferredDuringClick = duringClickCalls == [] && !w.inMouseDown
        let deadline = Date(timeIntervalSinceNow: 1.0)
        while calls.isEmpty && Date() < deadline { RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.01)) }
        let deliveredAfterClick = calls == ["window.keysBack"]

        // If firstResponder leaves web again before the deferred keysBack runs, the stale keysBack is dropped.
        _ = w.makeFirstResponder(tf)
        web.resetLeaving()
        calls.removeAll()
        clickTarget.onDown = { [weak w, weak web, weak tf] in
            if let w, let web, let tf {
                _ = w.makeFirstResponder(web)
                _ = w.makeFirstResponder(tf)
            }
        }
        if let down = NSEvent.mouseEvent(with: .leftMouseDown, location: NSPoint(x: 50, y: 50), modifierFlags: [],
                                         timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: w.windowNumber,
                                         context: nil, eventNumber: 2, clickCount: 1, pressure: 1) {
            w.sendEvent(down)
        }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.05))
        let droppedWhenResigned = calls == ["window.keysLeft"]

        check("CenterWeb: becomeFirstResponder emits window.keysBack symmetrically with resignFirstResponder keysLeft",
              initialWeb && enteredBack && movedToComposer && leftQueued && blockedWhileLeaving && returnedToWeb && backAfterReturn
              && deferredDuringClick && deliveredAfterClick && droppedWhenResigned)
    }
}

private final class ClickProbeView: NSView {
    var onDown: () -> Void
    init(frame: NSRect, onDown: @escaping () -> Void) { self.onDown = onDown; super.init(frame: frame) }
    required init?(coder: NSCoder) { fatalError() }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDown(with event: NSEvent) { onDown() }
}
