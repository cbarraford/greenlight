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
    var dirtyDashWebs = Set<ObjectIdentifier>()
    var dirtyTermWebs = Set<ObjectIdentifier>()
    var lastTreesObj: [String: Any]?
    var lastTreesJSON: ValidatedJSON?
    private var lastTermMetricsSig = ""
    private var serverStreamGen: UInt64 = 0
    private var localStreamGen: UInt64 = 0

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

    func isWebVisible(_ w: WKWebView) -> Bool {
        guard let win = w.window else { return true }
        return win.isVisible
    }

    func flushDirtyWebs() {
        guard let app else { return }
        if !dirtyDashWebs.isEmpty {
            let liveDash = Set(app.webs.map(ObjectIdentifier.init))
            dirtyDashWebs.formIntersection(liveDash)
            if !dirtyDashWebs.isEmpty, let payload: ValidatedJSON = dashSnapJSON ?? dashSnapObj.flatMap({ encodeJSONLiteral($0) }) {
                if dashSnapJSON == nil { dashSnapJSON = payload }
                for w in app.webs {
                    let id = ObjectIdentifier(w)
                    if dirtyDashWebs.contains(id), app.readyDash.contains(id), isWebVisible(w) {
                        dirtyDashWebs.remove(id)
                        w.dashboardJS.update(payload)
                    }
                }
            }
        }
        if !dirtyTermWebs.isEmpty {
            let liveTerm = Set(app.termWebs.map(ObjectIdentifier.init))
            dirtyTermWebs.formIntersection(liveTerm)
            if !dirtyTermWebs.isEmpty, let payload: ValidatedJSON = lastTreesJSON ?? lastTreesObj.flatMap({ encodeJSONLiteral($0) }) {
                if lastTreesJSON == nil { lastTreesJSON = payload }
                for w in app.termWebs {
                    let id = ObjectIdentifier(w)
                    if dirtyTermWebs.contains(id), isWebVisible(w) {
                        dirtyTermWebs.remove(id)
                        w.terminalJS.workspaces(payload)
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
            if server && serverSnapObj == nil && localSnapObj == nil, let app {
                for w in app.webs where app.readyDash.contains(ObjectIdentifier(w)) { w.dashboardJS.update(errObj) }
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

    // MARK: Snapshot Publication & Usage Reset

    func publishDashSnap(heartbeat: Bool = false) {
        guard let app else { return }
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
            app.indexSnapshotHosts(obj, fallbackHost: host)
            dashSnapJSON = js
        }
        dashSnapObj = obj
        app.greenlight.updateUsageCaps(obj["usage"] as? [[String: Any]])
        let snapMetrics = hostMetricsOf(serverSnapObj, !isLocalHost(host) ? localSnapObj : nil, primaryHost: host, secondaryHost: "local")
        syncHostMetrics(snapMetrics, pushToTerm: true)
        // nil means the rows did not change. An empty array still clears every consumer.
        let rows = compact ? nil : (obj["pucks"] as? [[String: Any]] ?? [])
        app.updateDashboardWork(rows)
        app.syncGlance(pucks: rows, usage: obj["usage"] as? [[String: Any]], refreshPucks: rows != nil)
        if rows != nil && (app.greenlight.inboxOpen || app.glancePop?.isShown == true) { app.greenlight.objectWillChange.send() }
        for w in app.webs where app.readyDash.contains(ObjectIdentifier(w)) {
            let id = ObjectIdentifier(w)
            if !compact || isWebVisible(w) {
                dirtyDashWebs.remove(id)
                if compact { w.dashboardJS.heartbeat(js) } else { w.dashboardJS.update(js) }
            } else {
                dirtyDashWebs.insert(id)
            }
        }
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
        restartSilentStreams()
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

    /// Refresh restarts a stream that sent no snapshot for 30 s (a hung ssh, a dash.py that only errs): its onExit starts it again.
    private func restartSilentStreams() {
        let quiet: (Date) -> Bool = { Date().timeIntervalSince($0) > 30 }
        if quiet(serverFrameAt), let p = dashProc, p.isRunning { p.terminate() }
        if quiet(localFrameAt), let p = localDashProc, p.isRunning { p.terminate() }
    }

    // MARK: Host Metrics & Trees

    func syncHostMetrics(_ raw: Any?, pushToTerm: Bool = false) {
        guard let app else { return }
        if app.termBridge.onMetrics == nil {
            app.termBridge.onMetrics = { [weak self] h, m in
                guard let self, let app = self.app, JSONSerialization.isValidJSONObject(m) else { return }
                self.bridgeHostMetrics[h] = m
                let patch: [String: Any] = [h: m]
                for c in app.allCenters { c.core.updateHostMetrics(patch, defaultHost: host) }
                if let js = encodeJSONLiteral(patch) {
                    for w in app.termWebs {
                        if self.isWebVisible(w) { w.terminalJS.setHostMetrics(js) }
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
        for c in app.allCenters { c.core.updateHostMetrics(merged, defaultHost: host) }
        if pushToTerm {
            let stripped = merged.mapValues { dict -> [String: Any] in
                var copy = dict; copy.removeValue(forKey: "ts"); return copy
            }
            let sig = Core.jsonKey(stripped)
            guard sig != lastTermMetricsSig else { return }
            lastTermMetricsSig = sig
            if lastTreesObj != nil { lastTreesObj?["hostMetrics"] = merged; lastTreesJSON = nil }
            if let js = encodeJSONLiteral(merged) {
                for w in app.termWebs {
                    if isWebVisible(w) { w.terminalJS.setHostMetrics(js) }
                    else { dirtyTermWebs.insert(ObjectIdentifier(w)) }
                }
            }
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
            let busy = call.did == "fetch" && !(side == .server ? went.server : went.mac)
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
        app?.termBridge.requestMetricsForReady(excluding: Set([TermBridgePool.hostKey(host), "local"]))
    }

    func publishTrees() {
        guard let app else { return }
        Diag.enter("publishTrees"); defer { Diag.leave() }
        let obj = treesToPublish(server: &serverTreesObj, local: &localTreesObj, merge: !isLocalHost(host), primaryHost: host,
                                 serverPending: !initialServerTreesDone,
                                 localPending: !initialLocalTreesDone && macSide)
        if var obj {
            var hm = bridgeHostMetrics
            if let fromTrees = obj["hostMetrics"] as? [String: [String: Any]] {
                for (k, v) in fromTrees { hm[k] = v }
            }
            if !hm.isEmpty { obj["hostMetrics"] = hm }
            if let js = encodeJSONLiteral(obj) {
                lastTreesObj = obj; lastTreesJSON = js
                app.paneReplay.add(obj["panes"])
                app.paneReplay.hold(obj["pane_events"], open: Set(app.termWins.keys))
                syncHostMetrics(hm)
                app.refreshProjects()
                for w in app.termWebs {
                    dirtyTermWebs.remove(ObjectIdentifier(w))
                    w.terminalJS.workspaces(js)
                }
            } else if !app.projectsLoaded {
                app.refreshProjects()
            }
        } else if !app.projectsLoaded {
            app.refreshProjects()  // fallback to projects.json so filtered L1 windows never hang on a failed trees fetch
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
        if let p = treesProc, Date().timeIntervalSince(treesAt) > 60 { p.terminate() }
        if let p = localTreesProc, Date().timeIntervalSince(localTreesAt) > 60 { p.terminate() }
    }

    func stopAll() {
        dashProc?.terminate(); dashProc = nil
        localDashProc?.terminate(); localDashProc = nil
        treesProc?.terminate(); treesProc = nil
        localTreesProc?.terminate(); localTreesProc = nil
    }
}
