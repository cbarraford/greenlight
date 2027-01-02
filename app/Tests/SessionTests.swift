import AppKit
import Foundation
import SwiftUI
import WebKit

private func checkSessionFlush(_ check: (String, Bool) -> Void) {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("gl-session-test-\(UUID().uuidString)")
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    func makeApp() -> App {
        let a = App()
        a.sessionDir = dir
        return a
    }
    let app = makeApp()
    func clearSnapshots() {
        try? FileManager.default.removeItem(at: app.sessionFile)
        try? FileManager.default.removeItem(at: app.dashStateFile)
    }
    clearSnapshots()
    let started = DispatchSemaphore(value: 0)
    let release = DispatchSemaphore(value: 0)
    let releasedInTime = DispatchSemaphore(value: 0)
    let failOnce = DispatchSemaphore(value: 0)
    failOnce.signal()
    app.sessionWriter = SessionWriter { data, url in
        if url.lastPathComponent == "session.json" {
            started.signal()
            if release.wait(timeout: .now() + 3) == .success { releasedInTime.signal() }
        } else if failOnce.wait(timeout: .now()) == .success {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: url, options: .atomic)
    }
    app.dashStatesLoaded = true
    app.dashStates = ["main": ["view": "list"]]
    app.writeSessionSnap()
    check("session: first replacement started", started.wait(timeout: .now() + 3) == .success)
    app.writeDashStates()
    DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) { release.signal() }
    app.flushSessionState(isHidden: false)
    let reopened = makeApp()
    reopened.loadDashStatesFromDisk()
    check("session: blocked replacement waited for release", releasedInTime.wait(timeout: .now()) == .success)
    check("session: quit drained the pending snapshot", reopened.loadSessionState() != nil)
    check("session: successful bytes written once", started.wait(timeout: .now()) == .timedOut)
    check("session: quit retried identical failed dashboard bytes", reopened.dashStates["main"]?["view"] as? String == "list")

    for hidden in [true, false] {
        let mode = hidden ? "hidden" : "restoring"
        app.restoringSession = !hidden
        app.sessionWriter = SessionWriter()
        let prior = Data("prior-\(hidden)".utf8)
        app.sessionWriter.enqueue(Data("older".utf8), to: app.sessionFile)
        app.sessionWriter.enqueue(prior, to: app.sessionFile)
        app.dashStates = ["main": ["hidden": hidden]]
        app.flushSessionState(isHidden: hidden)
        check("session: \(mode) quit preserves earlier session", (try? Data(contentsOf: app.sessionFile)) == prior)
        let restored = makeApp()
        restored.loadDashStatesFromDisk()
        check("session: \(mode) quit still saves dashboard", restored.dashStates["main"]?["hidden"] as? Bool == hidden)
    }

    let skipStarted = DispatchSemaphore(value: 0)
    let skipRelease = DispatchSemaphore(value: 0)
    let skipReleasedInTime = DispatchSemaphore(value: 0)
    let skippedPrior = Data("prior-both-skipped".utf8)
    clearSnapshots()
    app.restoringSession = false
    app.dashStatesLoaded = false
    app.sessionWriter = SessionWriter { data, url in
        skipStarted.signal()
        if skipRelease.wait(timeout: .now() + 3) == .success { skipReleasedInTime.signal() }
        try data.write(to: url, options: .atomic)
    }
    app.sessionWriter.enqueue(skippedPrior, to: app.sessionFile)
    check("session: skipped-payload queued write started", skipStarted.wait(timeout: .now() + 3) == .success)
    DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) { skipRelease.signal() }
    app.flushSessionState(isHidden: true)
    check("session: skipped-payload write waited for release", skipReleasedInTime.wait(timeout: .now()) == .success)
    check("session: quit drains queued writes when both payloads are skipped", (try? Data(contentsOf: app.sessionFile)) == skippedPrior)
    check("session: unloaded dashboard stays unwritten on quit", !FileManager.default.fileExists(atPath: app.dashStateFile.path))

    // Quit dashboard flush: awaits live WebViews, preserves state on nil/timeout, bounds hangs, handles re-entry & restoringSession
    clearSnapshots()
    let qApp = makeApp()
    qApp.sessionWriter = SessionWriter()
    let dummyWeb = WKWebView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
    let dummyWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 100, height: 100), styleMask: [], backing: .buffered, defer: false)
    dummyWin.contentView = dummyWeb
    qApp.viewWindows["hex"] = dummyWin
    qApp.dashStatesLoaded = true
    qApp.dashStates = ["view:hex": ["view": "overview"]]

    // Empty webs and restoringSession both return .terminateNow immediately
    check("session: quit dash flush with no webs terminates immediately",
          qApp.beginQuitDashFlush(webs: [], timeout: 0.2, query: { _, _ in }, reply: { _ in }) == .terminateNow)
    qApp.restoringSession = true
    check("session: quit dash flush during restoringSession terminates immediately",
          qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 0.2, query: { _, _ in }, reply: { _ in }) == .terminateNow)
    qApp.restoringSession = false

    // Normal async flush updates dashStates and replies once, then flushSessionState persists to disk
    var replies = 0
    let done = DispatchSemaphore(value: 0)
    let r1 = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 1.0, query: { _, finish in
        DispatchQueue.global().asyncAfter(deadline: .now() + 0.02) { finish(["view": "list"]) }
    }, reply: { ok in
        if ok { replies += 1 }
        done.signal()
    })
    let rReentry = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 1.0, query: { _, _ in }, reply: { _ in replies += 100 })
    check("session: quit dash flush defers termination and coalesces re-entry", r1 == .terminateLater && rReentry == .terminateLater)
    let deadline1 = Date().addingTimeInterval(2.0)
    while done.wait(timeout: .now()) != .success && Date() < deadline1 {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    qApp.flushSessionState(isHidden: false)
    let reloaded = makeApp()
    reloaded.loadDashStatesFromDisk()
    check("session: quit dash flush saves returned view and replies once",
          replies == 1 && reloaded.dashStates["view:hex"]?["view"] as? String == "list")

    // Hung WebView times out cleanly and late callback is ignored
    var lateFinish: (([String: Any]?) -> Void)?
    var timeoutReplies = 0
    let done2 = DispatchSemaphore(value: 0)
    let r2 = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 0.05, query: { _, finish in
        lateFinish = finish
    }, reply: { ok in
        if ok { timeoutReplies += 1 }
        done2.signal()
    })
    check("session: hung webview still returns terminateLater", r2 == .terminateLater)
    let deadline2 = Date().addingTimeInterval(2.0)
    while done2.wait(timeout: .now()) != .success && Date() < deadline2 {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    lateFinish?(["view": "stale"])
    RunLoop.main.run(until: Date().addingTimeInterval(0.02))
    check("session: hung webview times out once and ignores late state",
          timeoutReplies == 1 && qApp.dashStates["view:hex"]?["view"] as? String == "list")

    // Nil payload (unarmed page) does not overwrite existing state
    let done3 = DispatchSemaphore(value: 0)
    _ = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 1.0, query: { _, finish in finish(nil) }, reply: { _ in done3.signal() })
    let deadline3 = Date().addingTimeInterval(2.0)
    while done3.wait(timeout: .now()) != .success && Date() < deadline3 {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    check("session: unarmed nil flush preserves existing dashboard state",
          qApp.dashStates["view:hex"]?["view"] as? String == "list")

    // Production wrapper discovers loadedDashboardWebs(), defers termination, and routes through saveDashState
    var wrapperQueried = false
    let doneSave = DispatchSemaphore(value: 0)
    let rWrapper = qApp.beginQuitDashFlush(query: { web, finish in
        wrapperQueried = (web === dummyWeb)
        finish(["view": "blocked-by-saveDashState"])
    }, reply: { _ in doneSave.signal() })
    let deadlineSave = Date().addingTimeInterval(2.0)
    while doneSave.wait(timeout: .now()) != .success && Date() < deadlineSave {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    check("session: quit dash flush wrapper defers and routes through saveDashState without writing in test mode",
          rWrapper == .terminateLater && wrapperQueried && qApp.dashStates["view:hex"]?["view"] as? String == "list")

    // Main-queue nested modal loop (as when NSApp.terminate(nil) is called from DispatchQueue.main):
    // both async completion and timeout must fire via RunLoop.main (.common) without deadlocking.
    var modalCompletedInLoop = false
    var modalTimedOutInLoop = false
    let modalDone = DispatchSemaphore(value: 0)
    DispatchQueue.main.async {
        var modalReply = false
        var modalTimeoutReply = false
        let rModal = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 1.0, query: { _, finish in
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.02) { finish(["view": "fullsend"]) }
        }, reply: { ok in modalReply = ok })
        let d1 = Date().addingTimeInterval(1.0)
        while !modalReply && Date() < d1 { RunLoop.main.run(mode: .modalPanel, before: Date().addingTimeInterval(0.01)) }
        modalCompletedInLoop = (rModal == .terminateLater && modalReply)
        let rModalTimeout = qApp.beginQuitDashFlush(webs: [dummyWeb], timeout: 0.05, query: { _, _ in }, reply: { ok in modalTimeoutReply = ok })
        let d2 = Date().addingTimeInterval(1.0)
        while !modalTimeoutReply && Date() < d2 { RunLoop.main.run(mode: .modalPanel, before: Date().addingTimeInterval(0.01)) }
        modalTimedOutInLoop = (rModalTimeout == .terminateLater && modalTimeoutReply)
        modalDone.signal()
    }
    let deadline4 = Date().addingTimeInterval(2.5)
    while modalDone.wait(timeout: .now()) != .success && Date() < deadline4 {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    check("session: quit dash flush completes and times out inside a main-queue modal loop",
          modalCompletedInLoop && modalTimedOutInLoop && qApp.dashStates["view:hex"]?["view"] as? String == "fullsend")

    // AppSettings relaunch flag survives deferred termination and clears on cancellation
    let settings = AppSettings()
    settings.relaunch { /* returns while .terminateLater is pending */ }
    let keptAcrossDefer = settings.reopens
    settings.relaunch { settings.cancelRelaunch() }
    let clearedOnCancel = !settings.reopens
    check("session: relaunch preserves reopens across deferred quit and clears on cancel",
          keptAcrossDefer && clearedOnCancel)
}

func runSessionUnitTests(check: (String, Bool) -> Void) {
    checkSessionFlush(check)

    // 1. SessionSnap round-trip (every field: floors, frames, min/zoom/FS, split, order, key, share, settings, inbox)
    let snap = SessionSnap(
        version: 1,
        mainFloor: "basement",
        mainVisible: true,
        l1Floors: ["1": "greenlight", "2": "pipe"],
        termFloors: ["4": "basement"],
        windows: [
            WindowSnap(id: "main", frame: RectSnap(x: 100, y: 120, width: 1280, height: 800), visible: false, miniaturized: false, zoomed: false, fullScreen: false, splitPos: 820),
            WindowSnap(id: "term:0", frame: RectSnap(x: 100, y: 120, width: 1280, height: 800), visible: true, miniaturized: false, zoomed: true, fullScreen: false, splitPos: nil),
            WindowSnap(id: "l1:1", frame: RectSnap(x: 220, y: 140, width: 1100, height: 740), visible: true, miniaturized: true, zoomed: false, fullScreen: false, splitPos: 680),
            WindowSnap(id: "l1:2", frame: RectSnap(x: 50, y: 50, width: 1200, height: 760), visible: true, miniaturized: false, zoomed: false, fullScreen: true, splitPos: 740),
            WindowSnap(id: "l1:2:basement", frame: RectSnap(x: 50, y: 50, width: 1200, height: 760), visible: true, miniaturized: false, zoomed: false, fullScreen: false, splitPos: nil),
            WindowSnap(id: "settings", frame: RectSnap(x: 300, y: 200, width: 920, height: 640), visible: true, miniaturized: false, zoomed: false, fullScreen: false, splitPos: nil),
        ],
        order: ["l1:2:basement", "settings", "term:0", "l1:1", "l1:2"],
        keyWindow: "settings",
        fsShare: FSShareSnap(host: "l1:2", guest: "l1:2:basement"),
        settingsOpen: true,
        settingsTab: "Terminal",
        inboxOpen: false
    )
    let encoded = try? JSONEncoder().encode(snap)
    let decoded = encoded.flatMap { try? JSONDecoder().decode(SessionSnap.self, from: $0) }
    check("session: SessionSnap encodes and decodes all fields cleanly", decoded == snap)

    // 1b. Forward-compatible Codable: partial/minimal JSON decodes with defaults instead of failing
    let partialJSON = Data(#"{"version":1,"mainFloor":"greenlight","windows":[{"id":"main","frame":{"x":10,"y":20,"width":900,"height":700}}]}"#.utf8)
    let partial = try? JSONDecoder().decode(SessionSnap.self, from: partialJSON)
    check("session: SessionSnap and WindowSnap decode partial JSON with sensible defaults",
          partial?.mainFloor == "greenlight" && partial?.mainVisible == true
          && partial?.settingsTab == "General" && partial?.windows.first?.visible == true
          && partial?.windows.first?.miniaturized == false)

    // 1c. Dash state payload validation rejects invalid JSON numbers and oversized blobs
    check("session: isValidDashStatePayload accepts clean dicts and rejects NaN or oversized payloads",
          isValidDashStatePayload(["view": "list", "scroll": ["main": 120]])
          && !isValidDashStatePayload(["bad": Double.nan])
          && !isValidDashStatePayload(["big": String(repeating: "a", count: 2048)], maxBytes: 1024))

    // 2. Settings pane & floor validators fall back quietly on stale/invalid names
    check("session: validSettingsTab accepts Mac and Greenlight panes and falls back on unknown",
          validSettingsTab("Terminal") == "Terminal"
          && validSettingsTab("Repositories") == "Repositories"
          && validSettingsTab("DeletedPane") == "General"
          && validSettingsTab(nil) == "General")
    check("session: validFloor and validTermFloor fall back quietly on unknown values",
          validFloor("greenlight") == "greenlight"
          && validFloor("basement") == "basement"
          && validFloor("pipe") == "pipe"
          && validFloor("roof", fallback: "greenlight") == "greenlight"
          && validTermFloor("basement") == "basement"
          && validTermFloor("greenlight", fallback: "pipe") == "pipe")

    // 3. restoredWindowFrame: keeps on-screen monitor, rescues unplugged monitor onto screens[0], enforces minSize
    let mainScr = NSRect(x: 0, y: 0, width: 1440, height: 900)
    let extScr = NSRect(x: 1440, y: 0, width: 1920, height: 1080)
    let onExt = NSRect(x: 1600, y: 100, width: 1000, height: 700)
    check("session: restoredWindowFrame preserves a window on a connected external display",
          restoredWindowFrame(onExt, minSize: NSSize(width: 480, height: 520), screens: [mainScr, extScr]) == onExt)
    let rescued = restoredWindowFrame(onExt, minSize: NSSize(width: 480, height: 520), screens: [mainScr])
    check("session: restoredWindowFrame moves an unplugged-monitor window onto the main screen",
          mainScr.contains(rescued) && rescued.size == onExt.size)
    let tiny = restoredWindowFrame(NSRect(x: 40, y: 40, width: 300, height: 200), minSize: NSSize(width: 801, height: 520), screens: [mainScr])
    check("session: restoredWindowFrame grows a saved frame to minSize inside the screen",
          tiny.width == 801 && tiny.height == 520 && mainScr.contains(tiny))

    // 4. clampedSplitPos keeps both dashboard (>=480) and chat (>=320) usable
    check("session: clampedSplitPos clamps divider within dashboard and chat minimums",
          clampedSplitPos(200, width: 1200) == 480
          && clampedSplitPos(1100, width: 1200) == 879
          && clampedSplitPos(525, width: 801) == 480
          && clampedSplitPos(760, width: 1200) == 760)

    // 5. orderedRestoreIds preserves front-to-back order, excludes full-screen share guest, drops gone/hidden windows
    let ids = orderedRestoreIds(
        order: ["l1:2:basement", "gone:99", "settings", "term:0", "main", "term:0", "l1:2"],
        windows: snap.windows,
        share: snap.fsShare
    )
    check("session: orderedRestoreIds preserves order, drops hidden/gone/dupes, excludes valid fsShare guest, appends missing visible",
          ids == ["settings", "term:0", "l1:2", "l1:1"])
    // If share host is NOT full-screen, guest is restored as a normal window instead of being dropped
    let nonFSShare = FSShareSnap(host: "term:0", guest: "settings")
    let ids2 = orderedRestoreIds(order: ["settings", "term:0"], windows: snap.windows, share: nonFSShare)
    check("session: orderedRestoreIds keeps guest visible when share host is not full-screen",
          ids2.contains("settings") && ids2.contains("term:0"))
    // Duplicate window IDs in corrupt/hand-edited session.json must never trap uniqueKeysWithValues
    let duped = snap.windows + [snap.windows[1]]
    let idsDup = orderedRestoreIds(order: ["settings", "term:0"], windows: duped, share: nil)
    check("session: orderedRestoreIds handles duplicate window IDs without trapping",
          idsDup.first == "settings" && idsDup.filter { $0 == "term:0" }.count == 1)

    // 6. Per-session chat composer drafts persist independently across Core relaunches
    let s1 = -9101, s2 = -9102
    defer {
        for s in [s1, s2] {
            ud.removeObject(forKey: Core.draftKey(s))
            ud.removeObject(forKey: Core.scrollKey(s))
            let c = Core(session: s)
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
    }
    do {
        let c1 = Core(session: s1), c2 = Core(session: s2)
        c1.input = "Draft for main window"
        c2.input = "Draft for second Center window"
        c1.setChatScroll(top: 240, maxY: 800, atBottom: false)
        c2.setChatScroll(top: 790, maxY: 800, atBottom: true)
    }
    do {
        let r1 = Core(session: s1), r2 = Core(session: s2)
        check("session: per-window chat composer drafts survive relaunch independently",
              r1.input == "Draft for main window" && r2.input == "Draft for second Center window")
        check("session: per-window chat scroll restores when scrolled up and stays nil at bottom",
              r1.savedScroll?.top == 240 && r2.savedScroll == nil)
        // History recall must not overwrite the saved draft
        r1.recalling = true
        r1.input = "recalled history entry"
        r1.recalling = false
        check("session: recalling prompt history does not overwrite saved composer draft",
              ud.string(forKey: Core.draftKey(s1)) == "Draft for main window")
        r1.input = ""
        check("session: clearing composer removes saved draft immediately",
              ud.string(forKey: Core.draftKey(s1)) == nil)
        r1.light = { _, _ in }
        let prevSsh = sshOverride
        sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
        r1.clear()
        sshOverride = prevSsh
        let r1Again = Core(session: s1)
        check("session: clearing chat and emptying composer clears persisted draft and scroll",
              r1Again.input.isEmpty && r1Again.savedScroll == nil)
    }

    // 7. pendingMinimize preserves miniaturized: true during restore capture and clears once minimized
    do {
        final class FakeMinWindow: NSWindow {
            var fakeMin = false
            var minCalls = 0
            override var isMiniaturized: Bool { fakeMin }
            override func miniaturize(_ sender: Any?) { minCalls += 1; fakeMin = true }
        }
        let app = App()
        let w = FakeMinWindow(contentRect: NSRect(x: 40, y: 40, width: 900, height: 600),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
        app.pendingMinimize.insert(ObjectIdentifier(w))
        let midSnap = app.captureWindowSnap(id: "l1:3", w: w, split: nil, paneShown: false)
        check("session: pendingMinimize preserves miniaturized=true and visible=true before WindowServer commits",
              midSnap.miniaturized && midSnap.visible)
        app.miniaturizePending([w])
        check("session: miniaturizePending calls miniaturize(nil) on un-minimized pending windows",
              w.minCalls == 1 && w.isMiniaturized)
        app.miniaturizePending([w])
        check("session: miniaturizePending clears pendingMinimize once window reports isMiniaturized",
              w.minCalls == 1 && !app.pendingMinimize.contains(ObjectIdentifier(w)))
    }

    // 8. ChatView: a tall RunCard collapsing into a short reply in a fresh context leaves no phantom scroll height
    do {
        func findScrollViews(_ v: NSView) -> [NSScrollView] {
            ((v as? NSScrollView).map { [$0] } ?? []) + v.subviews.flatMap(findScrollViews)
        }
        let s = -9103
        let c = Core(session: s)
        defer {
            ud.removeObject(forKey: Core.draftKey(s))
            ud.removeObject(forKey: Core.scrollKey(s))
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
        c.light = { _, _ in }
        let prevSsh = sshOverride
        sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
        defer { sshOverride = prevSsh }

        let view = NSHostingView(rootView: ChatView(c: c))
        view.sizingOptions = []
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 800),
                         styleMask: [.titled, .resizable], backing: .buffered, defer: false)
        w.contentView = view
        w.layoutIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))

        c.clear()
        c.msgs.append(Msg(.you, "Check status"))
        let r = Run("Check status", on: c.chatHost)
        r.steps = (1...25).map { Step(id: "s\($0)", title: "Tool \($0)", detail: "cmd \($0)", out: "out \($0)", ok: true) }
        r.live = String(repeating: "Streaming line.\n\n", count: 15)
        c.run = r
        c.now = Date()
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        w.layoutIfNeeded()

        // Pick the transcript ScrollView (tallest) rather than ChatTabStrip's horizontal tab bar.
        let sv = findScrollViews(view).max(by: { $0.bounds.height < $1.bounds.height })
        let tallDocH = sv?.documentView?.bounds.height ?? 0
        let tallClipY = sv?.contentView.bounds.origin.y ?? 0

        let reply = Msg(.greenlight, "Everything looks clean.")
        reply.steps = r.steps
        reply.duration = 12.0
        c.msgs.append(reply)
        c.run = nil
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        w.layoutIfNeeded()

        let finalDocH = sv?.documentView?.bounds.height ?? 0
        let finalVisH = sv?.contentView.bounds.height ?? 0
        let finalClipY = sv?.contentView.bounds.origin.y ?? 0
        check("session: ChatView collapses cleanly after a tall RunCard with no phantom scroll or blank viewport",
              tallDocH > finalVisH && tallClipY > 0 && finalDocH < finalVisH && finalClipY <= 1)
    }

    // 8b. The line map (RunLooks.swift): a real click on a stop picks its step; and what a run leaves in its reply
    do {
        let s = -9105, c = Core(session: s)
        defer {
            ud.removeObject(forKey: Core.draftKey(s)); ud.removeObject(forKey: Core.scrollKey(s))
            try? FileManager.default.removeItem(at: c.transcriptFile); try? FileManager.default.removeItem(at: c.questionsURL)
        }
        c.light = { _, _ in }
        var w = NSWindow()
        func host(_ height: CGFloat, voice: Bool = false, reduceMotion: Bool? = nil) {  // off screen, a scroll view's later content gets no key views: each state gets a window of its own
            w.orderOut(nil); w.contentView = nil
            w = NSWindow(contentRect: NSRect(x: -9000, y: -9000, width: 420, height: height), styleMask: [.borderless], backing: .buffered, defer: false)
            w.isReleasedWhenClosed = false
            let root = voice ? AnyView(StageTranscript(c: c)) : AnyView(ChatView(c: c))
            let view = NSHostingView(rootView: root.environment(\.reduceMotionOverride, reduceMotion))
            w.contentView = view
            w.orderBack(nil)  // SwiftUI makes its key views only in a window that's in
            view.layoutSubtreeIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.5))
        }
        defer { w.orderOut(nil); w.contentView = nil }
        func all(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(all) }
        func tag(_ id: String) -> NSView? { w.contentView.map(all)?.first { $0.identifier?.rawValue == id } }
        func clickLast(again: Bool = false, height: CGFloat = 640, voice: Bool = false, reduceMotion: Bool? = nil) {  // the map's last stop
            if !again { host(height, voice: voice, reduceMotion: reduceMotion) }
            click("runLine") { NSPoint(x: $0.midX, y: $0.minY + 12) }
        }
        func click(_ id: String, at: (NSRect) -> NSPoint = { NSPoint(x: $0.midX, y: $0.midY) }) {
            guard let k = tag(id) else { return }
            let p = at(k.convert(k.bounds, to: nil))
            for t in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                NSEvent.mouseEvent(with: t, location: p, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                   windowNumber: w.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1).map(w.sendEvent)
            }
            RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        }
        /// The newest open step's row and what its transcript shows of the conversation, in the window.
        func rows() -> [NSView] { (w.contentView.map(all) ?? []).filter { $0.identifier?.rawValue == "runStep" } }
        func inSight() -> (at: NSRect, seen: NSRect, ok: Bool) {
            RunLoop.main.run(until: Date().addingTimeInterval(0.4))
            let row = rows().min { $0.convert($0.bounds, to: nil).minY < $1.convert($1.bounds, to: nil).minY }, clip = row?.enclosingScrollView?.contentView
            let at = row.map { $0.convert($0.bounds, to: nil) } ?? .zero, seen = clip.map { $0.convert($0.bounds, to: nil) } ?? .zero
            return (at, seen, at.height > 0 && seen.insetBy(dx: -1, dy: -1).contains(at))
        }
        UITestServer.runDemo(c, "parallel"); clickLast()
        let live = c.run?.picked
        clickLast(again: true)
        check("session: a click on a stop of the line map picks its step, and a second one lets go: \(live ?? -1)", live == 5 && c.run != nil && c.run?.picked == nil)
        clickLast(reduceMotion: true)
        let calm = c.run?.picked
        clickLast(again: true)
        check("session: the line map's stops are clicked the same under Reduce Motion: \(calm ?? -1)", calm == 5 && c.run != nil && c.run?.picked == nil)
        for voice in [false, true] {  // so short that the step opens below the fold, in the chat and in voice mode's transcript
            c.run?.picked = nil
            RunLoop.main.run(until: Date().addingTimeInterval(0.1))  // put away while the last window still shows it
            clickLast(height: 330, voice: voice)
            let at = inSight()
            check("session: the step picked on the line map scrolls into view\(voice ? " in voice mode too" : ""): \(at)", c.run?.picked == 5 && rows().count == 1 && at.ok)
        }
        c.run?.picked = nil
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        clickLast()
        let open = rows().count
        c.run?.steps[0].screens = [AgentScreen(id: "%7", text: "CI is green")]
        RunLoop.main.run(until: Date().addingTimeInterval(0.5))
        check("session: a picked step goes with the line map once the agents' screens take its place: \(open) \(rows().count)",
              open == 1 && tag("runLine") == nil && tag("runPane") != nil && rows().isEmpty)
        UITestServer.runDemo(c, "parallel")
        for i in 6...8 { c.run?.steps.append(Step(id: "extra-\(i)", title: "Extra", detail: "", ok: nil, start: Date(), end: nil)) }
        clickLast()
        check("session: a stop in the last seven rows still picks its original step", c.run?.picked == 8 && rows().count == 1)
        c.run = nil; UITestServer.runDemo(c, "long")
        let began = c.run?.start
        if let r = c.run { c.finish(r, ok: true, text: "Demo: done") }  // the real end of a run
        let finishedSteps = c.msgs.last?.steps ?? []
        check("session: a finished run's reply keeps when it began and how long it took, and marks an unreturned step no result",
              c.msgs.last?.start == began && began != nil && (c.msgs.last?.duration ?? 0) >= 85
              && finishedSteps.count == 4
              && finishedSteps.prefix(3).allSatisfy { $0.state == .done && $0.end != nil }
              && finishedSteps.last?.state == .noResult && finishedSteps.last?.end != nil
              && c.msgs.last?.failed == false)
        UITestServer.runDemo(c, "long")
        if let r = c.run { r.stopping = true; c.finish(r, ok: false, text: "Stopped.") }
        let cut = c.msgs.last?.steps.last
        check("session: a stopped run's open step ends as interrupted, not still running", cut?.ok == false && cut?.end != nil && cut?.out == "interrupted")

        let was = c.voice.look
        defer { c.voice.look = was }
        for (look, shown, other) in [("default", "runStack", "runList"), ("phosphor", "runList", "runStack")] {
            c.voice.look = lookNamed(look)
            c.msgs = []; c.run = nil  // so it's all in sight from the start
            UITestServer.runDemo(c, "long"); host(640)
            check("session: a long step stays on the \(look) look's own steps", tag(shown) != nil && tag(other) == nil && tag("runLine") == nil)
            if let r = c.run { c.finish(r, ok: true, text: "Demo: done") }
            host(640)
            let shut = tag("replySteps") == nil
            click("replyWorked")
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            let opened = (tag("replySteps")?.frame.height ?? 0) > 60  // four steps, not an empty box
            click("replyWorked")
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            check("session: a click on a reply's Worked line opens its finished steps, and a second one shuts them, \(look): \(shut) \(opened)",
                  shut && opened && tag("replySteps") == nil && c.msgs.last?.steps.count == 4)
        }

        // Issue #1178 (Review 3 B1): Escape closes a picked step while the chat composer NSTextView has focus,
        // without hijacking vim mode, history recall (hp >= 0), history search (hq != nil), or external text views.
        do {
            let sEsc = -9106
            let escCore = Core(session: sEsc)
            let prevVim = escCore.vim
            defer {
                escCore.vim = prevVim
                ud.removeObject(forKey: Core.draftKey(sEsc))
                ud.removeObject(forKey: Core.scrollKey(sEsc))
                try? FileManager.default.removeItem(at: escCore.transcriptFile)
                try? FileManager.default.removeItem(at: escCore.questionsURL)
            }
            escCore.light = { _, _ in }
            escCore.vim = false
            escCore.voice.look = lookNamed("default")  // the loop above ends on Phosphor, which has no line map
            let app = App()
            let escCenter = CenterWindowController(id: 91, core: escCore)
            app.centers[91] = escCenter
            let escWin = NSWindow(contentRect: NSRect(x: -9000, y: -9000, width: 420, height: 640),
                                  styleMask: [.titled], backing: .buffered, defer: false)
            escWin.isReleasedWhenClosed = false
            let root = NSView(frame: NSRect(x: 0, y: 0, width: 420, height: 640))
            escCenter.chat.frame = root.bounds
            root.addSubview(escCenter.chat)
            let outsideField = NSTextField(frame: NSRect(x: 0, y: 0, width: 100, height: 24))
            root.addSubview(outsideField)
            escWin.contentView = root
            escWin.orderBack(nil)
            defer { escWin.orderOut(nil); escWin.contentView = nil }
            UITestServer.runDemo(escCore, "parallel")
            escCenter.chat.layoutSubtreeIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.4))

            let composerResponder: NSView? = all(escCenter.chat).first {
                ($0 as? NSTextField)?.isEditable == true || ($0 as? NSTextView)?.isEditable == true
            }
            let focusedComposer = composerResponder.map { escWin.makeFirstResponder($0) } ?? false
            let isComposerTV = (escWin.firstResponder as? NSTextView)?.isDescendant(of: escCenter.chat) == true

            // Pick a step on the active run and close it via Escape with composer focused
            escCore.run?.picked = 2
            let clearedRun = app.handleChatEscape(in: escWin) && escCore.run?.picked == nil

            // A step picked before the agents' screens took the map's place isn't in view, so Escape isn't used up on it
            escCore.run?.picked = 2
            escCore.run?.steps[0].screens = [AgentScreen(id: "%7", text: "CI is green")]
            let hiddenLetsEscapeBy = !app.handleChatEscape(in: escWin) && escCore.run?.picked == nil
            escCore.run?.steps[0].screens = nil
            escCore.run?.picked = 2
            escCore.voice.look = lookNamed("phosphor")  // nor is it in Phosphor's list
            let phosphorLetsEscapeBy = !app.handleChatEscape(in: escWin) && escCore.run?.picked == nil
            escCore.voice.look = lookNamed("default")

            // Vim mode: Escape must not hijack vim
            escCore.run?.picked = 1
            escCore.vim = true
            let keptInVim = !app.handleChatEscape(in: escWin) && escCore.run?.picked == 1
            escCore.vim = false

            // History recall (hp >= 0): Escape must not hijack history recall
            escCore.hp = 0
            let keptInHistory = !app.handleChatEscape(in: escWin) && escCore.run?.picked == 1
            escCore.hp = -1

            // History search (hq != nil): Escape must not hijack Ctrl-R search
            escCore.hq = "test"
            let keptInSearch = !app.handleChatEscape(in: escWin) && escCore.run?.picked == 1
            escCore.hq = nil

            // NSTextView outside chat: Escape must not clear chat's picked step
            _ = escWin.makeFirstResponder(outsideField)
            let isOutsideTV = escWin.firstResponder is NSTextView
            let keptOutside = !app.handleChatEscape(in: escWin) && escCore.run?.picked == 1

            // Dashboard WKWebView keeps Escape while focused, and resignDashboardForPickedStep(in:) hands Escape to only that Center's chat
            let sEscB = -9107
            let escCoreB = Core(session: sEscB)
            defer {
                ud.removeObject(forKey: Core.draftKey(sEscB))
                ud.removeObject(forKey: Core.scrollKey(sEscB))
                try? FileManager.default.removeItem(at: escCoreB.transcriptFile)
                try? FileManager.default.removeItem(at: escCoreB.questionsURL)
            }
            escCoreB.light = { _, _ in }
            let escCenterB = CenterWindowController(id: 92, core: escCoreB)
            app.centers[92] = escCenterB
            let escWinB = NSWindow(contentRect: NSRect(x: -9000, y: -9000, width: 420, height: 640),
                                   styleMask: [.titled], backing: .buffered, defer: false)
            escWinB.isReleasedWhenClosed = false
            let rootB = NSView(frame: NSRect(x: 0, y: 0, width: 420, height: 640))
            escCenterB.chat.frame = rootB.bounds
            rootB.addSubview(escCenterB.chat)
            let dashWebB = WKWebView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
            rootB.addSubview(dashWebB)
            escWinB.contentView = rootB
            escWinB.orderBack(nil)
            defer { escWinB.orderOut(nil); escWinB.contentView = nil }
            UITestServer.runDemo(escCoreB, "parallel")
            escCoreB.run?.picked = 1

            let dashWeb = WKWebView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
            root.addSubview(dashWeb)
            _ = escWin.makeFirstResponder(dashWeb)
            _ = escWinB.makeFirstResponder(dashWebB)
            let webFocused = escWin.firstResponder is WKWebView && escWinB.firstResponder is WKWebView
            let keptForWeb = !app.handleChatEscape(in: escWin) && escCore.run?.picked == 1
            app.resignDashboardForPickedStep(in: escCoreB)
            let otherUnchanged = escWin.firstResponder is WKWebView
            let targetResigned = !(escWinB.firstResponder is WKWebView)
            app.resignDashboardForPickedStep(in: escCore)
            let webResigned = !(escWin.firstResponder is WKWebView)
            let clearedAfterResign = app.handleChatEscape(in: escWin) && escCore.run?.picked == nil

            check("session: Escape closes picked step while composer NSTextView has focus without hijacking vim, history, or external text views",
                  focusedComposer && isComposerTV && clearedRun && hiddenLetsEscapeBy && phosphorLetsEscapeBy
                  && keptInVim && keptInHistory && keptInSearch && isOutsideTV && keptOutside
                  && webFocused && keptForWeb && otherUnchanged && targetResigned && webResigned && clearedAfterResign)
        }
    }

    // 9. ChatScrollObserver: clearing chat cancels a pending savedScroll restore so later tall content stays at bottom
    do {
        func findScrollViews(_ v: NSView) -> [NSScrollView] {
            ((v as? NSScrollView).map { [$0] } ?? []) + v.subviews.flatMap(findScrollViews)
        }
        let s = -9104
        let seeded = Core.ChatScrollSnap(top: 120, frac: 0.2)
        ud.set(try? JSONEncoder().encode(seeded), forKey: Core.scrollKey(s))
        let c = Core(session: s)
        defer {
            ud.removeObject(forKey: Core.draftKey(s))
            ud.removeObject(forKey: Core.scrollKey(s))
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
        c.light = { _, _ in }
        let prevSsh = sshOverride
        sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
        defer { sshOverride = prevSsh }

        let hadSeeded = c.savedScroll?.top == 120
        let view = NSHostingView(rootView: ChatView(c: c))
        view.sizingOptions = []
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 500),
                         styleMask: [.titled, .resizable], backing: .buffered, defer: false)
        w.contentView = view
        w.layoutIfNeeded()
        // Short chat: ChatScrollObserver attaches with pendingRestore = 120, but maxY <= 2 so it stays pending
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))

        c.clear()
        for i in 1...18 {
            c.msgs.append(Msg(i % 2 == 1 ? .you : .greenlight, "Message \(i) " + String(repeating: "line\n", count: 3)))
        }
        // Wait past both restoreIfNeeded timers (0.08s + 0.2s)
        RunLoop.main.run(until: Date().addingTimeInterval(0.35))
        w.layoutIfNeeded()

        // Pick the transcript ScrollView (tallest) rather than ChatTabStrip's horizontal tab bar.
        let sv = findScrollViews(view).max(by: { $0.bounds.height < $1.bounds.height })
        let docH = sv?.documentView?.bounds.height ?? 0
        let visH = sv?.contentView.bounds.height ?? 0
        let maxY = max(0, docH - visH)
        let clipY = sv?.contentView.bounds.origin.y ?? 0
        check("session: ChatScrollObserver cancels stale pendingRestore after clear() when chat later grows",
              hadSeeded && c.savedScroll == nil && maxY > 400 && clipY > maxY - 60)
    }

    // 10. The thinking dots' rings go out from their start dot, moving or still, and each run picks its own
    do {
        let s = -9106, c = Core(session: s), keepLiveLine = c.liveLine
        let keepSize = fontSize, keepLook = chatLookId
        c.liveLine = false  // its row would go under the dots
        fontSize = 13; chatLookId = "default"  // the size gives the field its 9 rows, and Phosphor has no dots
        defer {
            c.liveLine = keepLiveLine
            fontSize = keepSize; chatLookId = keepLook
            ud.removeObject(forKey: Core.draftKey(s))
            ud.removeObject(forKey: Core.scrollKey(s))
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
        func root(_ v: some View, height: CGFloat, still: Bool) -> AnyView {
            AnyView(v.frame(width: 350, height: height, alignment: .bottom).environment(\.reduceMotionOverride, still))
        }
        func host(_ v: some View, height: CGFloat, still: Bool) -> (w: NSWindow, h: NSHostingView<AnyView>) {
            let h = NSHostingView(rootView: root(v, height: height, still: still))
            let w = NSWindow(contentRect: NSRect(x: -9000, y: -9000, width: 350, height: height), styleMask: [.borderless], backing: .buffered, defer: false)
            w.isReleasedWhenClosed = false
            w.contentView = h
            w.orderBack(nil)
            return (w, h)
        }
        func snap(_ h: NSView) -> NSBitmapImageRep? {
            h.layoutSubtreeIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            guard let rep = h.bitmapImageRepForCachingDisplay(in: h.bounds) else { return nil }
            h.cacheDisplay(in: h.bounds, to: rep)
            return rep
        }
        /// How blue each dot of the field at the bottom of `h` is, row by row: 25 by 9 at this width.
        func dots(_ h: NSView, _ shot: NSBitmapImageRep? = nil) -> [Double] {
            guard let rep = shot ?? snap(h) else { return [] }
            let k = CGFloat(rep.pixelsWide) / 350, top = h.bounds.height - CardStack.height + (CardStack.height - 8 * 14) / 2
            return (0..<9 * 25).map { i in
                guard let p = rep.colorAt(x: Int((7 + CGFloat(i % 25) * 14) * k), y: Int((top + CGFloat(i / 25) * 14) * k))?.usingColorSpace(.deviceRGB) else { return -1 }
                return Double(p.blueComponent - p.redComponent)
            }
        }
        func same(_ a: [Double], _ b: [Double]) -> Bool { a.count == 225 && b.count == 225 && zip(a, b).allSatisfy { abs($0 - $1) < 0.02 } }

        let first = host(DotField(start: DotStart(x: 0, y: 0)), height: CardStack.height, still: true)
        let last = host(DotField(start: DotStart(x: 0.99, y: 0.99)), height: CardStack.height, still: true)
        let atFirst = dots(first.h), firstLater = dots(first.h), atLast = dots(last.h)
        check("session: with Reduce Motion the thinking dots stay still, lit at their start dot",
              same(atFirst, firstLater) && atLast.count == 225 && (atFirst.first ?? 0) > (atFirst.last ?? 1) + 0.15 && (atLast.last ?? 0) > (atLast.first ?? 1) + 0.15)

        // Column 8 of the top row and row 5 of the first column are as far from the first dot (112, with the 1.6 stretch), so its rings light both alike in every frame. Rings from the middle don't.
        let moving = host(DotField(start: DotStart(x: 0, y: 0)), height: CardStack.height, still: false)
        // It looks until it has seen them lit and dark there, so a slow Mac only takes longer.
        var frames: [[Double]] = [], swing = 0.0
        let until = Date() + 30
        repeat {
            frames.append(dots(moving.h))
            let there = frames.compactMap { $0.count == 225 ? $0[8] : nil }
            swing = (there.max() ?? 0) - (there.min() ?? 0)
        } while (frames.count < 5 || swing < 0.15) && Date() < until
        check("session: the moving thinking dots' rings go out from their start dot",
              frames.allSatisfy { $0.count == 225 && abs($0[8] - $0[5 * 25]) < 0.1 } && swing >= 0.15)

        // As the app wires it, with no given start
        let run = Run("demo", on: "local"); run.status = "Thinking"; c.run = run
        let live = host(RunCard(r: run, c: c), height: 220, still: true)
        let shot = snap(live.h), before = dots(live.h, shot)
        run.status = "Mulling"
        let reshot = snap(live.h), refreshed = dots(live.h, reshot)
        let next = (0..<6).map { i -> [Double] in
            let r = Run("next \(i)", on: "local"); r.status = "Thinking"; c.run = r
            live.h.rootView = root(RunCard(r: r, c: c), height: 220, still: true)  // the same shape of view: another would rebuild the dots by itself
            return dots(live.h)
        }
        check("session: a thinking card keeps its random start dot when it refreshes, and new runs in its place pick their own",
              shot?.tiffRepresentation != reshot?.tiffRepresentation && same(before, refreshed) && next.allSatisfy { $0.count == 225 } && next.contains { !same(before, $0) })
        for w in [first.w, last.w, moving.w, live.w] { w.orderOut(nil); w.contentView = nil }
    }
}
