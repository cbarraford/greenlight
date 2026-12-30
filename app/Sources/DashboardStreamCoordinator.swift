import AppKit
import Foundation
import WebKit

/// Owns the dashboard snapshot (`dash.py stream 5 --trees`) and Basement trees (`dash.py trees`)
/// streaming/fetching lifecycle, delta parsing, dirty-webview flushing, rescans, and usage resets.
final class DashboardStreamCoordinator {
    private struct UncheckedBox<T>: @unchecked Sendable { let value: T }

    weak var app: App?

    var rescanning = false
    var serverFrameAt = Date.distantPast
    var localFrameAt = Date.distantPast
    var dashSnapObj: [String: Any]?
    var serverSnapObj: [String: Any]?
    var localSnapObj: [String: Any]?
    var primaryHost = host { didSet { if primaryHost != oldValue { initialLocalTreesDone = isLocalHost(primaryHost) } } }
    private(set) var serverError: [String: Any]?  // why the host has sent no board yet, as a scan_error
    var localScanned = false
    var initialServerTreesDone = false
    var initialLocalTreesDone = isLocalHost(host)

    var dashProc: Process?
    var localDashProc: Process?
    var dashSnapJSON: ValidatedJSON?
    var serverStreamState = DashStreamState()
    var localStreamState = DashStreamState()
    private var lastServerResyncAt = Date.distantPast
    private var lastLocalResyncAt = Date.distantPast
    var waitingForFirstFrame = false

    private let streamParseQ = DispatchQueue(label: "greenlight.stream.parse", qos: .userInitiated)
    /// Offload snapshot/trees merge & JSON encoding to `streamParseQ` in production/UI tests; synchronous in `--unittest` unless toggled.
    var asyncPublish = !unittest
    /// Optional test seam for screen-on state (defaults to `Diag.isScreenOn`).
    var screenOnOverride: Bool?
    var isScreenOn: Bool { screenOnOverride ?? Diag.isScreenOn }
    /// Optional test seam for Mac-side streaming (defaults to `macSide`).
    var macSideOverride: Bool?
    private var hasMacSide: Bool { macSideOverride ?? macSide }
    var dirtyDashWebs = Set<ObjectIdentifier>()
    var dirtyTermWebs = Set<ObjectIdentifier>()
    var webPaused = [ObjectIdentifier: Bool]()
    var lastTreesObj: [String: Any]?
    var lastTreesJSON: ValidatedJSON?
    private var lastTermMetricsSig = ""
    private var serverStreamGen: UInt64 = 0
    private var localStreamGen: UInt64 = 0
    private var dashPublishGen: UInt64 = 0
    private var treesPublishGen: UInt64 = 0
    private var dashFlushGen: UInt64 = 0
    private var treesFlushGen: UInt64 = 0
    private var pendingFullDashPublish = false
    private var pendingServerPanes: Any?
    private var pendingLocalPanes: Any?
    private var pendingServerPaneEvents: [[String: Any]] = []
    private var pendingLocalPaneEvents: [[String: Any]] = []
    var serverRestartBackoff = StreamRestartBackoff()
    var localRestartBackoff = StreamRestartBackoff()
    var serverStaleFetches = 0
    var localStaleFetches = 0

    var treesAgain = false
    var treesProc: Process?
    var localTreesProc: Process?
    var serverTreesObj: [String: Any]?
    var localTreesObj: [String: Any]?
    var treesAt = Date.distantPast
    var localTreesAt = Date.distantPast
    var localTreesAgain = false
    var streamTreesAt = Date.distantPast
    var localStreamTreesAt = Date.distantPast
    var serverTreesFetched = false
    var localTreesFetched = false
    var serverPokedAt = Date.distantPast
    var localPokedAt = Date.distantPast
    var treesSkips = [0, 0]
    var metricsAt = Date.distantPast
    var metricsAsks = 0
    var bridgeHostMetrics: [String: [String: Any]] = [:]
    private var bridgeMetricsGen: UInt64 = 0
    let secondaryMetrics = SecondaryHostMetricsPoller()
    private var usageResetGate = UsageResetGate()

    // MARK: Stream Startup & Dirty Flush

    /// The first --trees frame already lists the workspaces. Give it a head start
    /// over the first tick and visit, with a bounded fallback for each missing host.
    func startDashboardStreams() {
        waitingForFirstFrame = true
        app?.paneReplay.start()
        streamDash()
        if macSide { streamLocalDash() }
        DispatchQueue.main.asyncAfter(deadline: .now() + TreesPolicy.firstFrameWait) { [weak self] in
            guard let self else { return }
            self.waitingForFirstFrame = false
            self.fetchMissingInitialTrees()
        }
    }

    func fetchMissingInitialTrees(only: TreesSide? = nil) {
        let server = only != .mac && !initialServerTreesDone && treesProc == nil
        let local = only != .server && macSide && !initialLocalTreesDone && localTreesProc == nil
        if server || local { pushTrees(server: server, local: local) }
    }

    /// Pure visibility policy: detached views (`!hasWindow`) are never visible;
    /// in production (`!testMode`), hidden/occluded windows and display-sleep (`!screenOn`) also count as not visible.
    /// In `--uitest` (`testMode == true`), mounted windows stay deliverable so tests can inspect background/closed floors.
    static func webVisible(hasWindow: Bool, windowVisible: Bool, occluded: Bool, screenOn: Bool, testMode: Bool) -> Bool {
        guard hasWindow else { return false }
        if testMode { return true }
        return windowVisible && !occluded && screenOn
    }

    func isWebVisible(_ w: WKWebView, testMode: Bool = uitest) -> Bool {
        guard let win = w.window else { return false }
        return Self.webVisible(
            hasWindow: true,
            windowVisible: win.isVisible && !win.isMiniaturized && !w.isHiddenOrHasHiddenAncestor,
            occluded: !win.occlusionState.contains(.visible),
            screenOn: isScreenOn,
            testMode: testMode
        )
    }

    /// Pushes `window.glSetPaused(paused)` (with `body.paused` fallback) to every live dashboard, terminal, and stage WebView
    /// only when its effective visibility transitions.
    func syncWebPausedStates() {
        guard let app else { return }
        var liveIds = Set<ObjectIdentifier>()
        func apply(_ w: WKWebView, visible: Bool) {
            let id = ObjectIdentifier(w)
            liveIds.insert(id)
            let paused = !visible
            if webPaused[id] != paused {
                webPaused[id] = paused
                w.setPagePaused(paused)
            }
        }
        for w in app.webs where app.readyDash.contains(ObjectIdentifier(w)) {
            apply(w, visible: isWebVisible(w))
        }
        for w in app.termWebs {
            apply(w, visible: isWebVisible(w))
        }
        if let standby = app.standbyTermWeb, app.standbyTermReady {
            apply(standby, visible: false)
        }
        for c in app.allCenters {
            if let sw = c.core.voice.loadedStageWeb {
                apply(sw, visible: c.core.voice.on && !c.core.voice.transcript && isWebVisible(sw))
            }
            if let cw = c.core.canvas.loadedWeb {
                let visible = c.core.canvas.has && !c.core.canvas.collapsed && c.chatShown && isWebVisible(cw)
                if visible { c.core.canvas.restoreIfBlanked() }
                apply(cw, visible: visible)
            }
            if let pw = c.core.canvas.loadedPopoutWeb {
                apply(pw, visible: isWebVisible(pw))
            }
        }
        webPaused = webPaused.filter { liveIds.contains($0.key) }
    }

    func syncWebVisibility() {
        syncWebPausedStates()
        flushDirtyWebs()
        app?.kickBackgroundWork()
    }

    func resetBackoffsOnWake() {
        serverRestartBackoff.reset()
        localRestartBackoff.reset()
        serverStaleFetches = 0
        localStaleFetches = 0
    }

    func flushDirtyWebs() {
        guard let app else { return }
        if !dirtyDashWebs.isEmpty {
            let liveDash = Set(app.webs.map(ObjectIdentifier.init))
            dirtyDashWebs.formIntersection(liveDash)
            let readyVisible = app.webs.filter {
                let id = ObjectIdentifier($0)
                return dirtyDashWebs.contains(id) && app.readyDash.contains(id) && isWebVisible($0)
            }
            if !readyVisible.isEmpty {
                if let payload = dashSnapJSON {
                    for w in readyVisible {
                        dirtyDashWebs.remove(ObjectIdentifier(w))
                        w.dashboardJS.update(payload)
                    }
                } else if let snap = dashSnapObj {
                    if asyncPublish {
                        dashFlushGen &+= 1
                        let gen = dashFlushGen
                        let box = UncheckedBox(value: snap)
                        streamParseQ.async { [weak self] in
                            let encoded = encodeJSONLiteral(box.value)
                            DispatchQueue.main.async {
                                guard let self, let app = self.app, gen == self.dashFlushGen, let encoded else { return }
                                if self.dashSnapJSON == nil { self.dashSnapJSON = encoded }
                                let payload = self.dashSnapJSON ?? encoded
                                for w in app.webs {
                                    let id = ObjectIdentifier(w)
                                    if self.dirtyDashWebs.contains(id), app.readyDash.contains(id), self.isWebVisible(w) {
                                        self.dirtyDashWebs.remove(id)
                                        w.dashboardJS.update(payload)
                                    }
                                }
                            }
                        }
                    } else if let payload = encodeJSONLiteral(snap) {
                        dashSnapJSON = payload
                        for w in readyVisible {
                            dirtyDashWebs.remove(ObjectIdentifier(w))
                            w.dashboardJS.update(payload)
                        }
                    }
                }
            }
        }
        if !dirtyTermWebs.isEmpty {
            let liveTerm = Set(app.termWebs.map(ObjectIdentifier.init))
            dirtyTermWebs.formIntersection(liveTerm)
            let visibleTerms = app.termWebs.filter {
                dirtyTermWebs.contains(ObjectIdentifier($0)) && isWebVisible($0)
            }
            if !visibleTerms.isEmpty {
                if let payload = lastTreesJSON {
                    for w in visibleTerms {
                        dirtyTermWebs.remove(ObjectIdentifier(w))
                        w.terminalJS.workspaces(payload)
                    }
                } else if let trees = lastTreesObj {
                    if asyncPublish {
                        treesFlushGen &+= 1
                        let gen = treesFlushGen
                        let box = UncheckedBox(value: trees)
                        streamParseQ.async { [weak self] in
                            let encoded = encodeJSONLiteral(box.value)
                            DispatchQueue.main.async {
                                guard let self, let app = self.app, gen == self.treesFlushGen, let encoded else { return }
                                if self.lastTreesJSON == nil { self.lastTreesJSON = encoded }
                                let payload = self.lastTreesJSON ?? encoded
                                for w in app.termWebs {
                                    let id = ObjectIdentifier(w)
                                    if self.dirtyTermWebs.contains(id), self.isWebVisible(w) {
                                        self.dirtyTermWebs.remove(id)
                                        w.terminalJS.workspaces(payload)
                                    }
                                }
                            }
                        }
                    } else if let payload = encodeJSONLiteral(trees) {
                        lastTreesJSON = payload
                        for w in visibleTerms {
                            dirtyTermWebs.remove(ObjectIdentifier(w))
                            w.terminalJS.workspaces(payload)
                        }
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
        dashProc = ssh("\(pyCmd(on: primaryHost, env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees", on: primaryHost, mux: false, keepStdin: true,
                       onLine: { [weak self] l in self?.enqueueDashFrame(l, server: true, gen: gen) },
                       onExit: { [weak self] code in
            guard let self, self.serverStreamGen == gen else { return }
            self.closeStdin(self.dashProc)
            if let why = Self.streamFailure(self.primaryHost, code) { self.noServerBoard(why) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
                guard let self, self.serverStreamGen == gen else { return }
                self.streamDash()
            }
        })
    }

    /// Why `h`'s stream couldn't start, from its exit code. nil: it ran and then ended (a drop, a restart).
    static func streamFailure(_ h: String, _ rc: Int32, bundled: Bool = bundledBackend != nil, code: String? = nil) -> String? {
        let name = hostDisplayName(h), code = code ?? hostPaths(for: h).code
        switch rc {
        case 255 where !isLocalHost(h): return "Can’t reach \(name) over ssh. Check that it’s on, and that ssh connects in a terminal without asking anything."
        case misfit:
            let safeCode = !code.isEmpty && code.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || "~_./+-".contains($0)) } ? code : shellPath(code)
            return "This app and the Greenlight on \(name) are different versions. " + (bundled ? "Help › Set Up Greenlight says which one to update." : "Update both: “git -C \(safeCode) pull” there, and a new app/build.sh on this Mac.")
        case 2: return "Greenlight isn’t in \(code) on \(name). " + (bundled ? "Help › Set Up Greenlight installs it." : "Clone it there, as the README’s Quick start does.")
        case 127: return "There’s no python3 on \(name). Install Python 3.12 or newer there."
        default: return nil
        }
    }

    /// A stream's poke pipe (keepStdin), closed once it ends rather than whenever its Process is released.
    private func closeStdin(_ p: Process?) { try? (p?.standardInput as? Pipe)?.fileHandleForWriting.close() }

    func ensureLocalDashIfNeeded() {
        guard hasMacSide, localDashProc == nil else { return }
        if !localScanned {
            localScanned = true
            scanThenCleanUpLocal()
        }
        streamLocalDash()
    }

    func streamLocalDash() {
        guard hasMacSide else { return }
        localFrameAt = Date()
        localStreamState.reset()
        localStreamGen &+= 1
        let gen = localStreamGen
        localDashProc = ssh("\(pyCmd(on: "local", env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees", on: "local", mux: false, keepStdin: true,
                            onLine: { [weak self] l in self?.enqueueDashFrame(l, server: false, gen: gen) }, onExit: { [weak self] _ in
            guard let self, self.localStreamGen == gen else { return }
            self.closeStdin(self.localDashProc)
            self.localDashProc = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
                guard let self, self.localStreamGen == gen else { return }
                self.ensureLocalDashIfNeeded()
            }
        })
    }

    /// Replaces only unescaped unpaired UTF-16 surrogate escapes (`\ud800`–`\udfff`) with `\ufffd`,
    /// preserving valid surrogate pairs (`\ud83d\ude80`) and escaped literal backslashes (`\\ud83d`).
    private static func repairLoneSurrogates(_ s: String) -> String {
        let bytes = Array(s.utf8), n = bytes.count
        let rep = Array(#"\ufffd"#.utf8)
        func hex(_ b: UInt8) -> UInt16? {
            switch b {
            case 48...57: return UInt16(b - 48)
            case 65...70: return UInt16(b - 55)
            case 97...102: return UInt16(b - 87)
            default: return nil
            }
        }
        func uEscape(at i: Int) -> UInt16? {
            guard i + 5 < n, bytes[i] == 92, bytes[i + 1] == 117,
                  let a = hex(bytes[i + 2]), let b = hex(bytes[i + 3]),
                  let c = hex(bytes[i + 4]), let d = hex(bytes[i + 5]) else { return nil }
            return (a << 12) | (b << 8) | (c << 4) | d
        }
        var out = [UInt8]()
        out.reserveCapacity(n)
        var i = 0
        while i < n {
            if bytes[i] == 92 {
                if let u = uEscape(at: i), (0xD800...0xDFFF).contains(u) {
                    if u <= 0xDBFF, let low = uEscape(at: i + 6), (0xDC00...0xDFFF).contains(low) {
                        out.append(contentsOf: bytes[i..<(i + 12)])
                        i += 12
                    } else {
                        out.append(contentsOf: rep)
                        i += 6
                    }
                    continue
                }
                let end = min(i + 2, n)
                out.append(contentsOf: bytes[i..<end])
                i = end
                continue
            }
            out.append(bytes[i])
            i += 1
        }
        return String(decoding: out, as: UTF8.self)
    }

    /// Python writes half an emoji (`\ud83d`) as it is and JSONSerialization refuses the whole line: a frame that doesn't
    /// parse is read once more with only its unpaired surrogate escapes replaced.
    static func frameObject(_ l: String) -> [String: Any]? {
        let parse = { (s: String) in try? JSONSerialization.jsonObject(with: Data(s.utf8)) as? [String: Any] }
        return parse(l) ?? parse(repairLoneSurrogates(l))
    }

    private func enqueueDashFrame(_ l: String, server: Bool, gen: UInt64) {
        guard l.hasPrefix("{") else { return }
        streamParseQ.async { [weak self] in
            guard let obj = Self.frameObject(l) else { return }
            let box = UncheckedBox(value: obj)
            DispatchQueue.main.async {
                guard let self, gen == (server ? self.serverStreamGen : self.localStreamGen) else { return }
                self.dashFrameParsed(box.value, server: server)
            }
        }
    }

    /// One `dash.py stream --trees` line (full snapshot, compact `heartbeat`, or partial `delta`), from server or local Mac.
    func dashFrame(_ l: String, server: Bool) {
        guard l.hasPrefix("{"), let obj = Self.frameObject(l) else { return }
        dashFrameParsed(obj, server: server)
    }

    private func dashFrameParsed(_ obj: [String: Any], server: Bool) {
        Diag.enter("dashFrame"); defer { Diag.leave() }
        let action = server ? serverStreamState.apply(obj) : localStreamState.apply(obj)
        switch action {
        case let .error(errObj, basement):
            if let b = basement { takeTrees(b, server: server) }
            else if waitingForFirstFrame { fetchMissingInitialTrees(only: server ? .server : .mac) }
            if server, let why = errObj["error"] as? String { noServerBoard(why) }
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
                if let p = dashProc, p.isRunning {
                    closeStdin(p); p.terminate()
                    streamDash()
                } else {
                    serverStreamState.reset()
                    pushTrees(server: true, local: false)
                }
            } else {
                guard now.timeIntervalSince(lastLocalResyncAt) > 5 else { return }
                lastLocalResyncAt = now
                if let p = localDashProc, p.isRunning {
                    closeStdin(p); p.terminate()
                    streamLocalDash()
                } else {
                    localStreamState.reset()
                    pushTrees(server: false, local: true)
                }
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

    /// The host has sent no board yet: say why, or the Mac's own rows (often none) would pass for all of them,
    /// and an ssh exit 255 or a fast local error before the page is ready still reaches the connecting screen.
    private func noServerBoard(_ why: String) {
        guard serverSnapObj == nil, serverError?["why"] as? String != why else { return }
        serverError = ["msg": "\(hostDisplayName(primaryHost)) couldn’t load its workspaces", "why": why, "ts": Int(Date().timeIntervalSince1970)]
        if localSnapObj != nil {
            publishDashSnap()
        } else if let app {
            let errObj: [String: Any] = ["error": why]
            for w in app.webs where app.readyDash.contains(ObjectIdentifier(w)) { w.dashboardJS.update(errObj) }
        }
    }

    /// Replays the latest board snapshot—or an early pre-board error—when a dashboard webview becomes ready.
    func replayInitialBoard(to web: WKWebView) {
        if let js = dashSnapJSON { web.dashboardJS.update(js) }
        else if let snap = dashSnapObj { web.dashboardJS.update(snap) }
        else if let why = serverError?["why"] as? String { web.dashboardJS.update(["error": why]) }
    }

    private func noteFrame(server: Bool, listingFresh: Bool, listedAt: Any?) {
        let now = Date()
        if server {
            serverFrameAt = now
            serverRestartBackoff.reset()
        } else {
            localFrameAt = now
            localRestartBackoff.reset()
        }
        guard listingFresh else { return }
        if server {
            streamTreesAt = now
            serverStaleFetches = 0
        } else {
            localStreamTreesAt = now
            localStaleFetches = 0
        }
        retakeStreamTrees(server: server, listedAt: listedAt)
    }

    private func acceptSnapshot(_ board: [String: Any]?, server: Bool) {
        // Heartbeats and sidebar-only deltas already applied their metadata to the host's snapshot.
        guard let snap = board ?? (server ? serverStreamState.lastSnap : localStreamState.lastSnap) else { return }
        if server { serverSnapObj = snap; serverError = nil } else { localSnapObj = snap }
        publishDashSnap(heartbeat: board == nil)
    }

    /// An event can arrive even if listing the worktrees failed. Deliver it without advancing the listing clock.
    private func deliverPaneEvents(_ events: [[String: Any]]?, server: Bool) {
        guard let events, !events.isEmpty else { return }
        var payload = (server ? serverTreesObj : localTreesObj) ?? [:]
        payload["pane_events"] = events
        takeTrees(payload, server: server, refreshClock: false)
    }

    // MARK: Snapshot Publication & Usage Reset

    private static func buildDashSnapPayload(
        serverSnap: [String: Any]?,
        localSnap: [String: Any]?,
        serverError: [String: Any]?,
        currentDash: [String: Any]?,
        compact: Bool,
        primaryHost: String,
        encode: Bool
    ) -> (obj: [String: Any], js: ValidatedJSON?, metrics: [String: [String: Any]]?)? {
        let dual = !isLocalHost(primaryHost) && localSnap != nil
        let metrics = hostMetricsOf(serverSnap, !isLocalHost(primaryHost) ? localSnap : nil, primaryHost: primaryHost, secondaryHost: "local")
        if compact, var current = currentDash {
            let source = dual
                ? mergedDashboardMetadata(serverSnap, localSnap, primaryHost: primaryHost, secondaryHost: "local")
                : serverSnap ?? localSnap ?? [:]
            var patch = [String: Any]()
            for key in ["ts", "usage", "hostMetrics", "halves"] {
                current[key] = source[key]
                patch[key] = source[key]
            }
            let encoded = encode ? encodeJSONLiteral(patch) : nil
            if encode && encoded == nil { return nil }
            return (current, encoded, metrics)
        }
        let full = dual
            ? mergeSnapshots(serverSnap, localSnap, primaryHost: primaryHost, secondaryHost: "local", primaryError: serverError)
            : serverSnap ?? localSnap
        guard let full else { return nil }
        let encoded = encode ? encodeJSONLiteral(full) : nil
        if encode && encoded == nil { return nil }
        return (full, encoded, metrics)
    }

    func publishDashSnap(heartbeat: Bool = false) {
        guard let app else { return }
        Diag.enter("publishDashSnap"); defer { Diag.leave() }
        if !heartbeat { pendingFullDashPublish = true }
        let compact = heartbeat && dashSnapObj != nil && !pendingFullDashPublish
        let hasVisibleDash = app.webs.contains { app.readyDash.contains(ObjectIdentifier($0)) && isWebVisible($0) }
        // Full snapshots keep dashSnapJSON warm for instant reveal; compact heartbeats only need patch JSON if a dashboard is visible.
        let needEncode = !compact || hasVisibleDash
        dashPublishGen &+= 1
        let gen = dashPublishGen
        let primaryHost = self.primaryHost
        if asyncPublish {
            let srvBox = UncheckedBox(value: serverSnapObj)
            let locBox = UncheckedBox(value: localSnapObj)
            let errBox = UncheckedBox(value: serverError)
            let curBox = UncheckedBox(value: dashSnapObj)
            streamParseQ.async { [weak self] in
                guard let built = Self.buildDashSnapPayload(
                    serverSnap: srvBox.value,
                    localSnap: locBox.value,
                    serverError: errBox.value,
                    currentDash: curBox.value,
                    compact: compact,
                    primaryHost: primaryHost,
                    encode: needEncode
                ) else { return }
                let objBox = UncheckedBox(value: built.obj)
                let metricsBox = UncheckedBox(value: built.metrics)
                let js = built.js
                DispatchQueue.main.async {
                    guard let self, gen == self.dashPublishGen else { return }
                    self.applyPublishedDashSnap(obj: objBox.value, js: js, metrics: metricsBox.value, compact: compact)
                }
            }
            return
        }
        guard let built = Self.buildDashSnapPayload(
            serverSnap: serverSnapObj,
            localSnap: localSnapObj,
            serverError: serverError,
            currentDash: dashSnapObj,
            compact: compact,
            primaryHost: primaryHost,
            encode: needEncode
        ) else { return }
        applyPublishedDashSnap(obj: built.obj, js: built.js, metrics: built.metrics, compact: compact)
    }

    private func applyPublishedDashSnap(obj: [String: Any], js: ValidatedJSON?, metrics: [String: [String: Any]]?, compact: Bool) {
        guard let app else { return }
        dashFlushGen &+= 1  // invalidate any older in-flight flushDirtyWebs encode
        if compact {
            dashSnapJSON = nil  // a newly ready or revealed window must replay the updated full object
        } else {
            pendingFullDashPublish = false
            app.indexSnapshotHosts(obj, fallbackHost: primaryHost)
            dashSnapJSON = js
        }
        dashSnapObj = obj
        app.greenlight.updateUsageCaps(obj["usage"] as? [[String: Any]])
        syncHostMetrics(metrics, pushToTerm: true)
        // nil means the rows did not change. An empty array still clears every consumer.
        let rows = compact ? nil : (obj["pucks"] as? [[String: Any]] ?? [])
        app.updateDashboardWork(rows)
        app.syncGlance(pucks: rows, usage: obj["usage"] as? [[String: Any]], refreshPucks: rows != nil)
        if rows != nil && (app.greenlight.inboxOpen || app.glancePop?.isShown == true) { app.greenlight.objectWillChange.send() }
        var needFlush = false
        for w in app.webs where app.readyDash.contains(ObjectIdentifier(w)) {
            let id = ObjectIdentifier(w)
            if isWebVisible(w) {
                if compact {
                    if dirtyDashWebs.contains(id) {
                        // A window revealed after missing an earlier full snapshot must receive the full state, not just a heartbeat patch.
                        needFlush = true
                    } else if let js {
                        dirtyDashWebs.remove(id)
                        w.dashboardJS.heartbeat(js)
                    } else {
                        dirtyDashWebs.insert(id)
                        needFlush = true
                    }
                } else if let js {
                    dirtyDashWebs.remove(id)
                    w.dashboardJS.update(js)
                } else {
                    dirtyDashWebs.insert(id)
                    needFlush = true
                }
            } else {
                dirtyDashWebs.insert(id)
            }
        }
        if needFlush { flushDirtyWebs() }
    }

    /// Applies freshly fetched usage from `sourceHost` to both Center and Basement caches and republishes immediately.
    @discardableResult
    func applyUsageUpdate(_ freshUsage: [[String: Any]], from sourceHost: String, forTerminal: Bool = false) -> [[String: Any]] {
        guard let app else { return freshUsage }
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
            app.greenlight.updateUsageCaps(freshUsage)
            app.glance.update(usage: freshUsage, asked: app.askedWorkspaces)
        }
        if serverTreesObj != nil || localTreesObj != nil {
            publishTrees()
        }
        let dashUsage = updatedSnap ? (dashSnapObj?["usage"] as? [[String: Any]]) : nil
        let treesUsage = updatedTrees ? (lastTreesObj?["usage"] as? [[String: Any]]) : nil
        return (forTerminal ? (treesUsage ?? dashUsage) : (dashUsage ?? treesUsage)) ?? freshUsage
    }

    /// Executes a confirmed on-demand subscription usage reset via `dash.py usage-reset` on the owning host (issue 701).
    func runUsageReset(_ b: [String: Any], from web: WKWebView?, forTerminal: Bool, fallbackHost: String) {
        guard let app else { return }
        let sendResult: (WKWebView?, [String: Any]) -> Void = { target, payload in
            if forTerminal { target?.terminalJS.usageResetResult(payload) } else { target?.dashboardJS.usageResetResult(payload) }
        }
        let provider = (b["provider"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let sub = (b["subscription"] as? String ?? "default").trimmingCharacters(in: .whitespacesAndNewlines)
        guard isValidUsageToken(provider), sub == "default" || isValidUsageToken(sub) else {
            sendResult(web, ["ok": false, "status": "failed", "uncertain": false,
                             "provider": provider, "subscription": sub,
                             "message": "Invalid provider or subscription identifier."])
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
            sendResult(web, ["ok": false, "status": "failed", "uncertain": false,
                             "provider": provider, "subscription": sub,
                             "message": "A usage reset is already in progress for this subscription."])
            return
        }
        app.greenlight.active()
        var out = ""
        ssh("\(pyCmd(on: h))/dash.py usage-reset \(shellQuote(provider)) \(shellQuote(sub))", on: h, stdin: bodyJSON,
            onLine: { out += $0 }, onExit: { [weak self, weak web] code in
            self?.usageResetGate.end(gateKey)
            let parsed = out.hasPrefix("{") ? out.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            if var obj = parsed, JSONSerialization.isValidJSONObject(obj) {
                if let fresh = obj["usage"] as? [[String: Any]], let self {
                    obj["usage"] = self.applyUsageUpdate(fresh, from: h, forTerminal: forTerminal)
                }
                sendResult(web, obj)
            } else {
                let hostLabel = hostDisplayName(h)
                let fallback: [String: Any] = [
                    "ok": false, "status": "uncertain", "uncertain": true,
                    "provider": provider, "subscription": sub,
                    "message": "Reset outcome is uncertain: couldn't reach \(hostLabel) to confirm whether the reset completed (exit \(code)). Check your usage before trying again.",
                ]
                sendResult(web, fallback)
            }
        })
    }

    // MARK: Rescan & Cleanup

    /// A fresh greenlight scan, at launch and from the footer's ↻; the stream picks up the new last.json.
    func rescan() {
        guard let app, !rescanning else { return }
        rescanning = true
        app.greenlight.log(.greenlight, "Greenlight", .action, "rescanning every workspace")
        restartSilentStreams(force: true)
        let h = host
        ssh("\(py)/greenlight.py scan >/dev/null", onExit: { [weak self] code in
            self?.app?.greenlight.acted("Greenlight", "rescan", code, "", tell: false)  // the board, not a workspace: nothing for Chief
            DispatchQueue.main.async {
                guard let self else { return }
                self.rescanning = false
                self.app?.webs.forEach { $0.dashboardJS.rescanned(code) }
                self.app?.termWebs.forEach { $0.terminalJS.rescanned(code) }
                self.wantTrees(.action, only: .server)  // the Basement's footer: its ↻ stops, the new scan time follows
                if code == 0 { self.cleanupOnRescan(on: h) }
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

    /// A refresh deletes finished workspaces too: cleanup.py apply --rescan, after its own scan.
    private func cleanupOnRescan(on h: String) {
        guard rescanCleanupStubbed || (!uitest && !selftest && devDir == nil) else { return }
        ssh("\(pyCmd(on: h))/cleanup.py apply --rescan >/dev/null 2>&1", on: h, onExit: { [weak self] _ in
            DispatchQueue.main.async { self?.wantTrees(.action, only: treesSide(of: h)) }
        })
    }

    /// Restarts a stream that sent no snapshot for >30s (a hung ssh, a stuck dash.py): its onExit starts it again.
    /// When `force` is false (called from `tick()`), respects `isScreenOn` and exponential backoff (30s -> 60s -> 120s -> 300s).
    @discardableResult
    func restartSilentStreams(force: Bool = false, now: Date = Date()) -> (server: Bool, local: Bool) {
        if !force && !isScreenOn { return (false, false) }
        var restartedServer = false, restartedLocal = false
        let serverRunning = dashProc?.isRunning == true
        if force {
            if serverRunning && now.timeIntervalSince(serverFrameAt) > StreamRestartBackoff.silentThreshold {
                serverRestartBackoff.reset()
                dashProc?.terminate()
                restartedServer = true
            }
        } else if serverRestartBackoff.shouldRestart(frameAt: serverFrameAt, running: serverRunning, now: now) {
            dashProc?.terminate()
            restartedServer = true
        }
        let localRunning = localDashProc?.isRunning == true
        if force {
            if localRunning && now.timeIntervalSince(localFrameAt) > StreamRestartBackoff.silentThreshold {
                localRestartBackoff.reset()
                localDashProc?.terminate()
                restartedLocal = true
            }
        } else if localRestartBackoff.shouldRestart(frameAt: localFrameAt, running: localRunning, now: now) {
            localDashProc?.terminate()
            restartedLocal = true
        }
        return (restartedServer, restartedLocal)
    }

    // MARK: Host Metrics & Trees

    private func ensureMetricsHandlers() {
        guard let app else { return }
        if app.termBridge.onMetrics == nil {
            app.termBridge.onMetrics = { [weak self] h, m in
                self?.receiveBridgeHostMetrics(h, m)
            }
        }
        if secondaryMetrics.onMetrics == nil {
            secondaryMetrics.onMetrics = { [weak self] h, m in
                self?.receiveBridgeHostMetrics(h, m)
            }
        }
        if secondaryMetrics.onProbeError == nil {
            secondaryMetrics.onProbeError = { [weak self] h in
                self?.receiveSecondaryProbeError(h)
            }
        }
    }

    private func pushMetricsToTerm(_ payload: [String: [String: Any]]) {
        guard let app, let js = encodeJSONLiteral(payload) else { return }
        for w in app.termWebs {
            if isWebVisible(w) { w.terminalJS.setHostMetrics(js) }
            else { dirtyTermWebs.insert(ObjectIdentifier(w)) }
        }
    }

    func receiveBridgeHostMetrics(_ h: String, _ m: [String: Any]) {
        guard let app, JSONSerialization.isValidJSONObject(m) else { return }
        bridgeHostMetrics[h] = m
        bridgeMetricsGen &+= 1
        if var trees = lastTreesObj {
            var hm = (trees["hostMetrics"] as? [String: [String: Any]]) ?? [:]
            hm[h] = m
            trees["hostMetrics"] = hm
            lastTreesObj = trees
            lastTreesJSON = nil
            treesFlushGen &+= 1
        }
        let patch: [String: [String: Any]] = [h: m]
        for c in app.allCenters { c.core.updateHostMetrics(patch, defaultHost: host) }
        pushMetricsToTerm(patch)
    }

    private static func hasReadings(_ m: [String: Any]) -> Bool {
        m["cpu"] != nil || m["mem"] != nil || m["disk"] != nil || m["swap"] != nil
    }

    func receiveSecondaryProbeError(_ h: String) {
        if var existing = bridgeHostMetrics[h], Self.hasReadings(existing) {
            if (existing["stale"] as? Bool) == true { return }
            existing["stale"] = true
            receiveBridgeHostMetrics(h, existing)
            return
        }
        if (bridgeHostMetrics[h]?["error"] as? Bool) == true { return }
        receiveBridgeHostMetrics(h, ["error": true, "ts": Int(secondaryMetrics.now().timeIntervalSince1970)])
    }

    @discardableResult
    func clearSecondaryHostError(_ targetHost: String) -> Bool {
        guard !isLocalHost(targetHost), !sameHost(targetHost, host) else { return false }
        guard let existing = bridgeHostMetrics[targetHost],
              (existing["error"] as? Bool) == true,
              !Self.hasReadings(existing) else { return false }
        bridgeHostMetrics.removeValue(forKey: targetHost)
        bridgeMetricsGen &+= 1
        if var trees = lastTreesObj, var hm = trees["hostMetrics"] as? [String: [String: Any]] {
            hm.removeValue(forKey: targetHost)
            trees["hostMetrics"] = hm.isEmpty ? nil : hm
            lastTreesObj = trees
            lastTreesJSON = nil
            treesFlushGen &+= 1
        }
        return true
    }

    func markSecondaryHostStale(_ targetHost: String) {
        guard !isLocalHost(targetHost), !sameHost(targetHost, host) else { return }
        guard var existing = bridgeHostMetrics[targetHost],
              Self.hasReadings(existing),
              (existing["stale"] as? Bool) != true else { return }
        existing["stale"] = true
        receiveBridgeHostMetrics(targetHost, existing)
    }

    func probeSecondaryHostMetrics(_ targetHost: String, force: Bool = false) {
        guard !isLocalHost(targetHost), !sameHost(targetHost, host) else { return }
        ensureMetricsHandlers()
        let hadError = clearSecondaryHostError(targetHost)
        secondaryMetrics.probe(host: targetHost, force: force || hadError)
    }

    func syncHostMetrics(_ raw: Any?, pushToTerm: Bool = false) {
        guard let app else { return }
        ensureMetricsHandlers()
        var merged = bridgeHostMetrics
        if let map = raw as? [String: [String: Any]] {
            for (k, v) in map { merged[k] = v }
        } else if let d = raw as? [String: Any] {
            for (k, v) in extractHostMetrics(["hostMetrics": d], host: host) { merged[k] = v }
        }
        guard !merged.isEmpty else { return }
        for c in app.allCenters { c.core.updateHostMetrics(merged, defaultHost: host) }
        if pushToTerm {
            let stripped = merged.mapValues { dict -> [String: Any] in
                var copy = dict; copy.removeValue(forKey: "ts"); return copy
            }
            let sig = Core.jsonKey(stripped)
            guard sig != lastTermMetricsSig else { return }
            lastTermMetricsSig = sig
            if lastTreesObj != nil { lastTreesObj?["hostMetrics"] = merged; lastTreesJSON = nil; treesFlushGen &+= 1 }
            pushMetricsToTerm(merged)
        }
    }

    private func retakeStreamTrees(server: Bool, listedAt: Any?) {
        let last = server ? serverStreamState.lastBasement : localStreamState.lastBasement
        guard let b = streamTreesToRetake(last, fetched: server ? serverTreesFetched : localTreesFetched, fresh: true, listedAt: listedAt) else { return }
        takeTrees(b, server: server)
        let now = server ? serverTreesObj : localTreesObj
        if (now?["listedAt"] as? NSNumber) == (b["listedAt"] as? NSNumber) {
            if server { serverTreesFetched = false } else { localTreesFetched = false }
        }
    }

    func takeTrees(_ b: [String: Any], server: Bool, refreshClock: Bool = true) {
        if server {
            serverTreesObj = newerTrees(b, over: serverTreesObj)
            initialServerTreesDone = true
            if refreshClock { streamTreesAt = Date() }
            app?.paneReplay.start()
        } else {
            localTreesObj = newerTrees(b, over: localTreesObj)
            initialLocalTreesDone = true
            if refreshClock { localStreamTreesAt = Date() }
        }
        publishTrees()
    }

    var treesFreshAt: Date {
        treesFresh(fetch: treesAt, server: streamTreesAt, local: localStreamTreesAt, needsLocal: macSide, localFetch: localTreesAt)
    }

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

    func wantTrees(_ ask: TreesAsk, only: TreesSide? = nil) {
        let now = Date()
        if ask == .action || ask == .visit {
            if only == nil || only == .server { serverStaleFetches = 0 }
            if only == nil || only == .mac { localStaleFetches = 0 }
        }
        var calls = [(TreesSide, TreesCall)]()
        for side in [TreesSide.server] + (macSide ? [.mac] : []) where only == nil || only == side {
            let effectiveAsk: TreesAsk
            if case let .tick(every) = ask {
                let staleCount = side == .server ? serverStaleFetches : localStaleFetches
                effectiveAsk = .tick(every: staleTreesInterval(base: every, consecutiveStaleFetches: staleCount))
            } else {
                effectiveAsk = ask
            }
            var call = treesCall(effectiveAsk, treesHost(side), now: now)
            if call == .poke {
                if !pokeStream(side) { call = .fetch("down") }  // a stand-in or a closed pipe: no frame is coming
                else if side == .server { serverPokedAt = now } else { localPokedAt = now }
            }
            calls.append((side, call))
        }
        let wants = { (s: TreesSide) in calls.contains { $0.0 == s && $0.1.did == "fetch" } }
        let went = wants(.server) || wants(.mac) ? pushTrees(server: wants(.server), local: wants(.mac)) : (server: false, mac: false)
        for (side, call) in calls {
            let busy = call.did == "fetch" && !(side == .server ? went.server : went.mac)
            if !busy, case .tick = ask, case let .fetch(why) = call, why == "stale" || why == "down" {
                if side == .server { serverStaleFetches += 1 } else { localStaleFetches += 1 }
            }
            noteTrees(ask, side, busy ? .skip("busy") : call)
        }
    }

    func pokeStream(_ side: TreesSide) -> Bool {
        guard let p = side == .server ? dashProc : localDashProc, p.isRunning,
              let fd = (p.standardInput as? Pipe)?.fileHandleForWriting.fileDescriptor, fd >= 0 else { return false }
        let fl = fcntl(fd, F_GETFL)
        if fl >= 0 && fl & O_NONBLOCK == 0 { _ = fcntl(fd, F_SETFL, fl | O_NONBLOCK) }  // never block the main thread on a full pipe
        var nl: UInt8 = 10
        return Darwin.write(fd, &nl, 1) == 1  // SIGPIPE is ignored: a dead ssh's EPIPE is a -1
    }

    private func noteTrees(_ ask: TreesAsk, _ side: TreesSide, _ call: TreesCall) {
        let i = side == .server ? 0 : 1
        if case .tick = ask, case .skip = call { treesSkips[i] += 1; return }
        Diag.event("trees", ["op": ask.token, "on": side == .server ? "server" : "mac", "did": call.did, "reason": call.why, "skips": treesSkips[i]])
        treesSkips[i] = 0
    }

    func askBridgeMetrics() {
        metricsAt = Date(); metricsAsks += 1
        ensureMetricsHandlers()
        app?.termBridge.requestMetricsForReady(excluding: Set([TermBridgePool.hostKey(host), "local"]))
        if let app {
            let hosts = app.openSecondaryHosts().filter { !app.termBridge.isReady(on: $0) }
            if !hosts.isEmpty { secondaryMetrics.probeAll(hosts) }
        }
    }

    private static func mergeTreesObject(
        server: [String: Any]?,
        local: [String: Any]?,
        merge: Bool,
        primaryHost: String,
        serverPending: Bool,
        localPending: Bool,
        bridgeMetrics: [String: [String: Any]]
    ) -> (obj: [String: Any], hm: [String: [String: Any]], fromTrees: [String: [String: Any]])? {
        var srv = server, loc = local
        guard var obj = treesToPublish(
            server: &srv,
            local: &loc,
            merge: merge,
            primaryHost: primaryHost,
            serverPending: serverPending,
            localPending: localPending
        ) else { return nil }
        let fromTrees = (obj["hostMetrics"] as? [String: [String: Any]]) ?? [:]
        var hm = bridgeMetrics
        for (k, v) in fromTrees { hm[k] = v }
        if !hm.isEmpty { obj["hostMetrics"] = hm }
        return (obj, hm, fromTrees)
    }

    private static func hasUrgentTreesPayload(_ obj: [String: Any]) -> Bool {
        if let panes = obj["panes"] as? [Any], !panes.isEmpty { return true }
        if let panes = obj["panes"] as? [String: Any], !panes.isEmpty { return true }
        if let events = obj["pane_events"] as? [[String: Any]], !events.isEmpty { return true }
        if let trees = obj["trees"] as? [[String: Any]] {
            for t in trees {
                if let auto = t["auto"] as? [Any], !auto.isEmpty { return true }
                if let auto = t["auto"] as? [String: Any], !auto.isEmpty { return true }
            }
        }
        return false
    }

    func publishTrees() {
        guard let app else { return }
        Diag.enter("publishTrees"); defer { Diag.leave() }
        // Accumulate one-shot pane states/events until a publish actually applies on main so an async supersede never drops them.
        let openWins = Set(app.termWins.keys)
        if let p = serverTreesObj?["panes"] {
            app.paneReplay.add(p)
            pendingServerPanes = p
            serverTreesObj?["panes"] = nil
        }
        if let p = localTreesObj?["panes"] {
            app.paneReplay.add(p)
            pendingLocalPanes = p
            localTreesObj?["panes"] = nil
        }
        if let pe = serverTreesObj?["pane_events"] {
            app.paneReplay.hold(pe, open: openWins)
            if let list = pe as? [[String: Any]] { pendingServerPaneEvents.append(contentsOf: list) }
            serverTreesObj?["pane_events"] = nil
        }
        if let pe = localTreesObj?["pane_events"] {
            app.paneReplay.hold(pe, open: openWins)
            if let list = pe as? [[String: Any]] { pendingLocalPaneEvents.append(contentsOf: list) }
            localTreesObj?["pane_events"] = nil
        }
        var srvSnap = serverTreesObj
        if srvSnap != nil {
            if let p = pendingServerPanes { srvSnap?["panes"] = p }
            if !pendingServerPaneEvents.isEmpty { srvSnap?["pane_events"] = pendingServerPaneEvents }
        }
        var locSnap = localTreesObj
        if locSnap != nil {
            if let p = pendingLocalPanes { locSnap?["panes"] = p }
            if !pendingLocalPaneEvents.isEmpty { locSnap?["pane_events"] = pendingLocalPaneEvents }
        }

        let merge = !isLocalHost(host)
        let primaryHost = self.primaryHost
        let serverPending = !initialServerTreesDone
        let localPending = !initialLocalTreesDone && macSide
        let hmBridge = bridgeHostMetrics
        let metricsGen = bridgeMetricsGen
        treesPublishGen &+= 1
        let gen = treesPublishGen

        guard let merged = Self.mergeTreesObject(
            server: srvSnap,
            local: locSnap,
            merge: merge,
            primaryHost: primaryHost,
            serverPending: serverPending,
            localPending: localPending,
            bridgeMetrics: hmBridge
        ) else {
            if !app.projectsLoaded {
                app.refreshProjects()  // fallback to projects.json so filtered L1 windows never hang on a failed trees fetch
            }
            return
        }
        // Keep lastTreesObj atomically up to date on main (e.g. listOk/uitestMark on fetch completion) while offloading JSON serialization.
        lastTreesObj = merged.obj
        lastTreesJSON = nil
        syncHostMetrics(merged.hm)
        app.refreshProjects()

        if asyncPublish {
            encodeAndApplyPublishedTrees(obj: merged.obj, fromTrees: merged.fromTrees, gen: gen, metricsGen: metricsGen)
            return
        }
        applyPublishedTrees(obj: merged.obj, js: encodeJSONLiteral(merged.obj))
    }

    private func encodeAndApplyPublishedTrees(
        obj: [String: Any],
        fromTrees: [String: [String: Any]],
        gen: UInt64,
        metricsGen: UInt64
    ) {
        let objBox = UncheckedBox(value: obj)
        let fromTreesBox = UncheckedBox(value: fromTrees)
        streamParseQ.async { [weak self] in
            let js = encodeJSONLiteral(objBox.value)
            DispatchQueue.main.async {
                guard let self, gen == self.treesPublishGen else { return }
                if metricsGen != self.bridgeMetricsGen {
                    var reconciled = objBox.value
                    var hm = self.bridgeHostMetrics
                    for (k, v) in fromTreesBox.value { hm[k] = v }
                    reconciled["hostMetrics"] = hm.isEmpty ? nil : hm
                    self.encodeAndApplyPublishedTrees(
                        obj: reconciled,
                        fromTrees: fromTreesBox.value,
                        gen: gen,
                        metricsGen: self.bridgeMetricsGen
                    )
                    return
                }
                self.applyPublishedTrees(obj: objBox.value, js: js)
            }
        }
    }

    private func applyPublishedTrees(obj: [String: Any], js: ValidatedJSON?) {
        guard let app, let js else { return }
        treesFlushGen &+= 1  // invalidate any older in-flight flushDirtyWebs encode
        pendingServerPanes = nil
        pendingLocalPanes = nil
        pendingServerPaneEvents.removeAll()
        pendingLocalPaneEvents.removeAll()
        lastTreesObj = obj
        lastTreesJSON = js
        let urgent = Self.hasUrgentTreesPayload(obj)
        for w in app.termWebs {
            let id = ObjectIdentifier(w)
            if urgent || isWebVisible(w) {
                dirtyTermWebs.remove(id)
                w.terminalJS.workspaces(js)
            } else {
                dirtyTermWebs.insert(id)
            }
        }
    }

    @discardableResult
    func pushTrees(server: Bool = true, local: Bool = true) -> (server: Bool, mac: Bool) {
        let mac = local && macSide
        let queued = (server: server && treesProc != nil && !treesAgain, mac: mac && localTreesProc != nil && !localTreesAgain)
        if server && treesProc != nil { treesAgain = true }
        if mac && localTreesProc != nil { localTreesAgain = true }
        let goServer = server && treesProc == nil, goMac = mac && localTreesProc == nil
        guard goServer || goMac else { return queued }
        let started = Date(); app?.paneReplay.start()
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
                    guard got != nil || self.serverTreesObj != nil else { return }
                    self.localTreesObj = afterFetch(self.localTreesObj, got: got, frameNewer: self.localStreamTreesAt > started)
                    self.localTreesFetched = true
                    self.publishTrees()
                }
            }
        })
    }

    func terminateHungTreeFetches() {
        if let p = treesProc, Date().timeIntervalSince(treesAt) > 60 { terminateProcessGroup(p) }
        if let p = localTreesProc, Date().timeIntervalSince(localTreesAt) > 60 { terminateProcessGroup(p) }
        secondaryMetrics.terminateHungProbes()
    }

    func stopAll() {
        serverStreamGen &+= 1
        localStreamGen &+= 1
        secondaryMetrics.stopAll()
        closeStdin(dashProc); closeStdin(localDashProc)
        for p in [dashProc, localDashProc, treesProc, localTreesProc] { terminateProcessGroup(p) }
        dashProc = nil; localDashProc = nil; treesProc = nil; localTreesProc = nil
    }
}
