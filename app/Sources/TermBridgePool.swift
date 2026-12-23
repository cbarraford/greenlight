import Foundation
import WebKit

/// Manages one persistent `scripts/term_bridge.py` process per host (main-thread only).
/// Multiplexes all terminal pane PTY I/O + a `gl-warm-*` standby shell in the focused pane’s folder over one
/// pipe/SSH stream (~12ms local / ~20-40ms remote tab open), with automatic fallback to SshMux/Pty.
final class TermBridgePool {
    static let maxInput = 2 * 1024 * 1024
    final class PaneHooks {
        var inputRejected: () -> Void = {}
        let onOpened: (Bool) -> Void
        let onOutput: (String, Bool) -> Void
        let onExit: (Int32) -> Void
        init(onOpened: @escaping (Bool) -> Void, onOutput: @escaping (String, Bool) -> Void, onExit: @escaping (Int32) -> Void) {
            self.onOpened = onOpened; self.onOutput = onOutput; self.onExit = onExit
        }
    }
    final class Bridge {
        let host: String
        let proc: Process
        let inHandle: FileHandle
        let reader: PipeReader
        let writeQ = DispatchQueue(label: "greenlight.termbridge.write")
        var ready = false, wasReady = false, closed = false
        let startedAt = Date()
        private var qClosed = false
        var maxInput = 1024 * 1024  // older bridges have a 1 MiB queue
        var panes = [String: PaneHooks]()
        var sendOverride: (([String: Any]) -> Void)?
        init(host: String, proc: Process, inHandle: FileHandle, reader: PipeReader) {
            self.host = host; self.proc = proc; self.inHandle = inHandle; self.reader = reader
        }
        func send(_ obj: [String: Any]) {
            guard !closed else { return }
            if let sendOverride { sendOverride(obj); return }
            guard JSONSerialization.isValidJSONObject(obj),
                  var raw = try? JSONSerialization.data(withJSONObject: obj, options: .withoutEscapingSlashes) else { return }
            raw.append(10)
            let payload = raw, h = inHandle
            writeQ.async { [weak self] in
                guard let self, !self.qClosed else { return }
                try? h.write(contentsOf: payload)
            }
        }
        func shutdown() {
            guard !closed else { return }
            closed = true
            let h = inHandle
            writeQ.async { [weak self] in
                self?.qClosed = true
                try? h.close()
            }
            reader.cancel()
            if proc.isRunning { proc.terminate() }
        }
    }

    static let unsupportedCooldown: TimeInterval = 60
    static let reconnectDelay: TimeInterval = 2

    private var bridges = [String: Bridge]()
    private var draining = [Bridge]()
    private var paneBridge = [String: Bridge]()
    private var cooldown = [String: Date]()
    private var lastWarm = [String: [String: String]]()
    private var stopping = false
    var onMetrics: ((String, [String: Any]) -> Void)?
    private var turnSeq: UInt64 = 0
    private var turnCallbacks = [String: (bridgeId: ObjectIdentifier, done: ([String: Any]) -> Void)]()

    private func failPendingTurns(for b: Bridge) {
        let bid = ObjectIdentifier(b)
        let matching = turnCallbacks.filter { $0.value.bridgeId == bid }
        for (reqId, entry) in matching {
            turnCallbacks.removeValue(forKey: reqId)
            entry.done(["error": "bridge_closed"])
        }
    }

    static func hostKey(_ h: String) -> String { isLocalHost(h) ? "local" : h }

    /// Warm hint to send immediately when a bridge reaches `ready`: replays `lastWarm` if recorded,
    /// otherwise primes a warm shell for local and primary remote hosts so the first pane open hits warm.
    static func readyWarmHint(hostKey: String, primaryHost: String, lastWarm: [String: String]?) -> [String: String]? {
        if let lastWarm { return lastWarm }
        if hostKey == "local" || hostKey == Self.hostKey(primaryHost) {
            return ["op": "warm", "cwd": "", "from": ""]
        }
        return nil
    }

    /// Warm hint to replenish immediately after `open()` consumes a standby shell on a host.
    static func warmHintAfterOpen(cwd: String, from: String, existing: [String: String]?) -> [String: String] {
        if !cwd.isEmpty || !from.isEmpty || existing == nil {
            return ["op": "warm", "cwd": cwd, "from": from]
        }
        return existing ?? ["op": "warm", "cwd": cwd, "from": from]
    }

    /// A `pane_open` `why` token: why a pane can't open on its host's bridge right now.
    static func skipReason(exists: Bool, ready: Bool, cooldownUntil: Date?, now: Date) -> String {
        if exists { return ready ? "ready" : "not_ready" }
        if let until = cooldownUntil, now < until { return "cooldown" }
        return "no_bridge"
    }

    /// Read before `warm` / `open`, which call `ensure()` and would turn `no_bridge` into `not_ready`.
    func skipReason(on targetHost: String) -> String {
        let key = Self.hostKey(targetHost)
        return Self.skipReason(exists: bridges[key] != nil, ready: bridges[key]?.ready == true, cooldownUntil: cooldown[key], now: Date())
    }

    /// The `bridge` lifecycle event: tokens and numbers only, never the host. `secs` (diag.py's p50/p95 per kind) is
    /// time-to-ready on `ready` only; the other events carry the bridge's age as `up_secs`, so lifetimes don't skew it.
    private static func lifecycle(_ did: String, key: String, bridge b: Bridge? = nil, _ extra: [String: Any] = [:]) {
        var f: [String: Any] = ["did": did, "host_kind": key == "local" ? "local" : "remote"]
        if let b { f[did == "ready" ? "secs" : "up_secs"] = (Date().timeIntervalSince(b.startedAt) * 1000).rounded() / 1000 }
        Diag.event("bridge", f.merging(extra) { cur, _ in cur })
    }

    static func isBase64(_ s: String) -> Bool {
        !s.isEmpty && s.utf8.allSatisfy { b in
            (b >= 65 && b <= 90) || (b >= 97 && b <= 122) || (b >= 48 && b <= 57) || b == 43 || b == 47 || b == 61
        }
    }

    static func launchSpec(for targetHost: String) -> (exe: String, args: [String], env: [String: String])? {
        let p = hostPaths(for: targetHost)
        var env = Pty.ptyEnv()
        if isLocalHost(targetHost) {
            let codeDir = (p.code as NSString).expandingTildeInPath
            let script = codeDir + "/scripts/term_bridge.py"
            guard FileManager.default.fileExists(atPath: script) else { return nil }
            let pyBins = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
            guard let pyBin = pyBins.first(where: { FileManager.default.fileExists(atPath: $0) }) else { return nil }
            env["GREENLIGHT_HOME"] = (p.home as NSString).expandingTildeInPath
            env["GREENLIGHT_TMUX_SOCKET"] = tmuxSocketName
            return (pyBin, [script], env)
        }
        let script = "\(shellPath(p.code))/scripts/term_bridge.py"
        let remote = App.fastPathPrefix
            + "[ -f \(script) ] && GREENLIGHT_HOME=\(shellPath(p.home)) GREENLIGHT_TMUX_SOCKET=\(shellQuote(tmuxSocketName)) exec python3 \(script)"
        let args = ["-T", "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "BatchMode=yes",
                    "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
                    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
            + devSsh(targetHost) + ["--", targetHost, "exec sh -c " + shellQuote(remote)]
        return (sshBin, args, env)
    }

    func ensure(_ targetHost: String) {
        guard !stopping, !uitest, !unittest else { return }
        let key = Self.hostKey(targetHost)
        if bridges[key] != nil { return }
        if let until = cooldown[key], Date() < until { return }
        guard let spec = Self.launchSpec(for: targetHost) else { return }
        let proc = Process(), inPipe = Pipe(), outPipe = Pipe()
        proc.executableURL = URL(fileURLWithPath: spec.exe)
        proc.arguments = spec.args
        proc.environment = spec.env
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = FileHandle.nullDevice
        enum ParsedEvent {
            case ready(Int)
            case inputRejected(String)
            case opened(id: String, warm: Bool)
            case out(id: String, d: String, mark: Bool)
            case exit(id: String, code: Int32)
            case metrics([String: Any])
            case turn(id: String, result: [String: Any])
        }
        final class LineBuf { var data = Data() }
        final class BridgeBox { weak var b: Bridge? }
        let buf = LineBuf(), box = BridgeBox(), ioQ = DispatchQueue(label: "greenlight.termbridge.io")
        let reader = PipeReader(outPipe.fileHandleForReading, on: ioQ) { [weak self] chunk in
            buf.data.append(chunk)
            var parsed = [ParsedEvent]()
            var start = buf.data.startIndex
            while let nl = buf.data[start...].firstIndex(of: 10) {
                let line = Data(buf.data[start..<nl])
                start = buf.data.index(after: nl)
                guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                      let event = obj["e"] as? String else { continue }
                switch event {
                case "ready": parsed.append(.ready(obj["max_input"] as? Int ?? 1024 * 1024))
                case "input_rejected":
                    if let id = obj["id"] as? String { parsed.append(.inputRejected(id)) }
                case "opened":
                    if let id = obj["id"] as? String { parsed.append(.opened(id: id, warm: obj["warm"] as? Bool ?? false)) }
                case "out":
                    if let id = obj["id"] as? String, let d = obj["d"] as? String, Self.isBase64(d) {
                        parsed.append(.out(id: id, d: d, mark: obj["mark"] as? Bool ?? false))
                    }
                case "exit":
                    if let id = obj["id"] as? String { parsed.append(.exit(id: id, code: Int32(obj["code"] as? Int ?? 0))) }
                case "metrics":
                    if let m = obj["metrics"] as? [String: Any] { parsed.append(.metrics(m)) }
                case "turn":
                    if let id = obj["id"] as? String, let r = obj["result"] as? [String: Any] {
                        parsed.append(.turn(id: id, result: r))
                    }
                default: break
                }
            }
            if start > buf.data.startIndex { buf.data.removeSubrange(buf.data.startIndex..<start) }
            if !parsed.isEmpty {
                let batch = parsed
                DispatchQueue.main.async { [weak self] in
                    guard let self, let b = box.b else { return }
                    let isActive = self.bridges[b.host] === b
                    let isDraining = !isActive && self.draining.contains { $0 === b }
                    guard isActive || isDraining else { return }
                    for ev in batch {
                        switch ev {
                        case let .inputRejected(id):
                            b.panes[id]?.inputRejected()
                        case let .ready(limit):
                            guard isActive else { continue }
                            b.maxInput = min(Self.maxInput, limit)
                            b.ready = true; b.wasReady = true
                            self.cooldown[b.host] = nil
                            Self.lifecycle("ready", key: b.host, bridge: b)
                            b.send(["op": "config", "tmux_opts": App.tmuxOpts, "hooks": App.paneRecorderHooks(for: b.host),
                                    "tmux_mark": "\u{1b}]6973;greenlight-tmux\u{07}", "run_mark": "\u{1b}]6973;greenlight-run\u{07}",
                                    "fresh_mark": "\u{1b}]6973;greenlight-fresh\u{07}"])
                            if let hint = Self.readyWarmHint(hostKey: b.host, primaryHost: host, lastWarm: self.lastWarm[b.host]) {
                                self.lastWarm[b.host] = hint
                                b.send(hint)
                            }
                            b.send(["op": "metrics"])
                        case let .opened(id, warm):
                            b.panes[id]?.onOpened(warm)
                        case let .out(id, d, mark):
                            b.panes[id]?.onOutput(d, mark)
                        case let .exit(id, code):
                            if let hooks = b.panes.removeValue(forKey: id) {
                                if self.paneBridge[id] === b { self.paneBridge[id] = nil }
                                hooks.onExit(code)
                                self.pruneIfDrained(b)
                            }
                        case let .metrics(m):
                            self.onMetrics?(b.host, m)
                        case let .turn(id, result):
                            if let entry = self.turnCallbacks.removeValue(forKey: id) { entry.done(result) }
                        }
                    }
                }
            }
        }
        let b = Bridge(host: key, proc: proc, inHandle: inPipe.fileHandleForWriting, reader: reader)
        box.b = b
        proc.terminationHandler = { [weak self, weak b] _ in
            DispatchQueue.main.async {
                guard let self, let b else { return }
                self.bridgeExited(b)
            }
        }
        do { try proc.run() } catch {
            reader.cancel()
            try? inPipe.fileHandleForWriting.close()
            cooldown[key] = Date().addingTimeInterval(Self.unsupportedCooldown)
            Self.lifecycle("cooldown", key: key, ["reason": "spawn"])
            return
        }
        bridges[key] = b
        Self.lifecycle("start", key: key)
    }

    func isReady(on targetHost: String) -> Bool {
        bridges[Self.hostKey(targetHost)]?.ready == true
    }

    func hasPane(_ id: String) -> Bool { paneBridge[id] != nil }

    func paneIds(prefix: String) -> [String] { paneBridge.keys.filter { $0.hasPrefix(prefix) } }

    func activePaneCount(on targetHost: String) -> Int {
        bridges[Self.hostKey(targetHost)]?.panes.count ?? 0
    }

    func warm(host targetHost: String, cwd: String, from: String) {
        guard !stopping, !uitest, !unittest else { return }
        let key = Self.hostKey(targetHost)
        let hint = ["op": "warm", "cwd": cwd, "from": from]
        lastWarm[key] = hint
        if let b = bridges[key], b.ready {
            b.send(hint)
        } else {
            ensure(targetHost)
        }
    }

    func open(id: String, host targetHost: String, session: String, cwd: String, cols: Int, rows: Int, run: String,
              from: String = "", hooks: PaneHooks) -> Bool {
        let key = Self.hostKey(targetHost)
        guard let b = bridges[key], b.ready else {
            ensure(targetHost)
            return false
        }
        b.panes[id] = hooks
        paneBridge[id] = b
        b.send(["op": "open", "id": id, "session": session, "cwd": cwd, "cols": cols, "rows": rows, "run": run, "from": from])
        let replenish = Self.warmHintAfterOpen(cwd: cwd, from: from, existing: lastWarm[key])
        lastWarm[key] = replenish
        b.send(replenish)
        return true
    }

    /// Registers a mock ready bridge for offline unit tests (never spawns a subprocess).
    func registerReadyBridgeForTesting(host targetHost: String, primaryHost: String = host, onSend: @escaping ([String: Any]) -> Void) {
        let key = Self.hostKey(targetHost)
        let pipe = Pipe()
        let reader = PipeReader(pipe.fileHandleForReading, on: DispatchQueue(label: "greenlight.termbridge.test")) { _ in }
        reader.cancel()
        let b = Bridge(host: key, proc: Process(), inHandle: pipe.fileHandleForWriting, reader: reader)
        b.sendOverride = onSend
        b.ready = true
        b.wasReady = true
        bridges[key] = b
        if let hint = Self.readyWarmHint(hostKey: key, primaryHost: primaryHost, lastWarm: lastWarm[key]) {
            lastWarm[key] = hint
            b.send(hint)
        }
    }

    func inputLimit(id: String) -> Int { paneBridge[id]?.maxInput ?? Self.maxInput }

    func write(id: String, text: String) -> Bool {
        guard let b = paneBridge[id], b.ready, !b.closed else { return false }
        b.send(["op": "in", "id": id, "d": Data(text.utf8).base64EncodedString()])
        return true
    }

    func resize(id: String, cols: Int, rows: Int) -> Bool {
        guard let b = paneBridge[id], b.ready, !b.closed else { return false }
        b.send(["op": "size", "id": id, "cols": cols, "rows": rows])
        return true
    }

    func close(id: String, session: String? = nil, kill: Bool = false) {
        guard let b = paneBridge.removeValue(forKey: id) else { return }
        b.panes[id] = nil
        var msg: [String: Any] = ["op": "close", "id": id, "kill": kill]
        if let session { msg["session"] = session }
        b.send(msg)
        pruneIfDrained(b)
    }

    func killSession(host targetHost: String, session: String) -> Bool {
        guard let b = bridges[Self.hostKey(targetHost)], b.ready else { return false }
        b.send(["op": "kill", "session": session])
        return true
    }

    func requestMetrics(on targetHost: String) {
        guard !stopping, !uitest, !unittest else { return }
        if let b = bridges[Self.hostKey(targetHost)], b.ready { b.send(["op": "metrics"]) }
    }

    func requestMetricsForReady(excluding skip: Set<String> = []) {
        guard !stopping, !uitest, !unittest else { return }
        for (key, b) in bridges where b.ready && !skip.contains(key) {
            b.send(["op": "metrics"])
        }
    }

    func requestTurn(session: String, on targetHost: String, done: @escaping ([String: Any]) -> Void) -> Bool {
        guard !stopping else { return false }
        let key = Self.hostKey(targetHost)
        guard let b = bridges[key], b.ready else { return false }
        turnSeq &+= 1
        let reqId = "t-\(turnSeq)"
        turnCallbacks[reqId] = (bridgeId: ObjectIdentifier(b), done: done)
        b.send(["op": "turn", "id": reqId, "session": session])
        return true
    }

    func fail(host targetHost: String, exceptPane: String? = nil) {
        let key = Self.hostKey(targetHost)
        guard let b = bridges.removeValue(forKey: key) else { return }
        failPendingTurns(for: b)
        let active = b.panes
        Self.lifecycle("fail", key: key, bridge: b, ["panes": active.count])
        b.panes.removeAll()
        for id in active.keys where paneBridge[id] === b { paneBridge[id] = nil }
        b.shutdown()
        for (id, hooks) in active where id != exceptPane {
            hooks.onExit(255)
        }
        scheduleReconnect(key)
    }

    /// Retires pre-wake / pre-roam remote bridges for new tabs without interrupting healthy live tabs:
    /// idle bridges close immediately; busy ones drain until their panes exit (or ServerAlive disconnects them).
    func retireAll(primaryHost: String = "") {
        cooldown = cooldown.filter { $0.key == "local" }
        var toEnsure = Set<String>()
        for (key, b) in Array(bridges) where key != "local" {
            bridges[key] = nil
            Self.lifecycle("retire", key: key, bridge: b, ["panes": b.panes.count])
            if b.panes.isEmpty {
                failPendingTurns(for: b)
                b.shutdown()
            } else {
                draining.append(b)
            }
            toEnsure.insert(key)
        }
        if !primaryHost.isEmpty && !isLocalHost(primaryHost) { toEnsure.insert(Self.hostKey(primaryHost)) }
        for key in toEnsure { ensure(key) }
    }

    func stopAll() {
        stopping = true
        for b in bridges.values { failPendingTurns(for: b); b.shutdown() }
        for b in draining { failPendingTurns(for: b); b.shutdown() }
        turnCallbacks.removeAll()
        bridges.removeAll()
        draining.removeAll()
        paneBridge.removeAll()
    }

    private func pruneIfDrained(_ b: Bridge) {
        guard b.panes.isEmpty, let i = draining.firstIndex(where: { $0 === b }) else { return }
        draining.remove(at: i)
        b.shutdown()
    }

    private func bridgeExited(_ b: Bridge) {
        let wasActive = bridges[b.host] === b
        if wasActive {
            bridges[b.host] = nil
        } else if let i = draining.firstIndex(where: { $0 === b }) {
            draining.remove(at: i)
        } else {
            return
        }
        b.shutdown()
        failPendingTurns(for: b)
        let active = b.panes
        Self.lifecycle("died", key: b.host, bridge: b,
                       ["rc": Int(b.proc.terminationStatus), "was_ready": b.wasReady, "draining": !wasActive, "panes": active.count])
        b.panes.removeAll()
        for id in active.keys where paneBridge[id] === b { paneBridge[id] = nil }
        // Unexpected bridge death is always connection-lost (255), never normal exit (0):
        // emitting 0 on a local bridge crash would close all local tabs and tmux kill-session them.
        for (_, hooks) in active {
            hooks.onExit(255)
        }
        guard wasActive, !stopping else { return }
        if b.wasReady {
            scheduleReconnect(b.host)
        } else {
            cooldown[b.host] = Date().addingTimeInterval(Self.unsupportedCooldown)
            Self.lifecycle("cooldown", key: b.host, bridge: b, ["reason": "exit"])
        }
    }

    private func scheduleReconnect(_ key: String) {
        guard !stopping, !uitest, !unittest else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.reconnectDelay) { [weak self] in
            self?.ensure(key)
        }
    }
}

/// Coalesces terminal PTY/bridge output per WKWebView to cut WebContent IPC calls during bursts while keeping
/// interactive keystroke echo latency at ~0ms (main-thread only).
final class TermFeedBatcher {
    struct Entry {
        weak var web: WKWebView?
        var chunks: [(Int, String)] = []
        var bytes: Int = 0
        var lastFlushAt: TimeInterval = 0
        var work: DispatchWorkItem?
    }

    static let flushInterval: TimeInterval = 0.006  // 6ms (~166Hz ceiling, well inside a 16ms frame)
    static let immediateEchoGap: TimeInterval = 0.008  // idle for >=8ms: small interactive echoes flush immediately
    static let immediateEchoMaxB64 = 10_924  // 8 KiB raw: a wide terminal's redraw can be several KiB
    static let maxBatchB64Bytes = 44_000  // ~32KB raw bytes

    private var entries = [ObjectIdentifier: Entry]()
    /// Test/injection seam for dispatching a flushed batch; production defaults to `web.callJSTermFeedBatch`.
    var dispatch: (WKWebView, [(Int, String)]) -> Void = { web, chunks in web.callJSTermFeedBatch(chunks) }
    var now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }

    func enqueue(web: WKWebView, tid: Int, b64: String) {
        guard !b64.isEmpty else { return }
        let key = ObjectIdentifier(web)
        let t = now()
        var e = entries[key] ?? Entry(web: web)
        e.web = web
        if e.chunks.isEmpty && b64.utf8.count <= Self.immediateEchoMaxB64 && (t - e.lastFlushAt) >= Self.immediateEchoGap {
            e.lastFlushAt = t
            entries[key] = e
            dispatch(web, [(tid, b64)])
            return
        }
        e.chunks.append((tid, b64))
        e.bytes += b64.utf8.count
        if e.bytes >= Self.maxBatchB64Bytes {
            e.work?.cancel(); e.work = nil
            let batch = e.chunks
            e.chunks = []; e.bytes = 0; e.lastFlushAt = t
            entries[key] = e
            dispatch(web, batch)
            return
        }
        if e.work == nil {
            let item = DispatchWorkItem { [weak self] in self?.flush(key: key) }
            e.work = item
            entries[key] = e
            DispatchQueue.main.asyncAfter(deadline: .now() + Self.flushInterval, execute: item)
        } else {
            entries[key] = e
        }
    }

    /// Flushes all pending chunks for `web` immediately (e.g., before delivering `term.exited`).
    func flush(web: WKWebView) {
        flush(key: ObjectIdentifier(web))
    }

    private func flush(key: ObjectIdentifier) {
        guard var e = entries[key] else { return }
        e.work?.cancel(); e.work = nil
        let batch = e.chunks
        e.chunks = []; e.bytes = 0; e.lastFlushAt = now()
        if let web = e.web {
            entries[key] = e
            if !batch.isEmpty { dispatch(web, batch) }
        } else {
            entries.removeValue(forKey: key)
        }
    }

    /// Drops buffered chunks for one closed pane without affecting sibling panes in the same window.
    func clear(web: WKWebView, tid: Int) {
        let key = ObjectIdentifier(web)
        guard var e = entries[key] else { return }
        e.chunks.removeAll { $0.0 == tid }
        e.bytes = e.chunks.reduce(0) { $0 + $1.1.utf8.count }
        if e.chunks.isEmpty { e.work?.cancel(); e.work = nil }
        entries[key] = e
    }

    /// Drops all buffered chunks for a reloading or closing webview.
    func clear(web: WKWebView) {
        let key = ObjectIdentifier(web)
        entries[key]?.work?.cancel()
        entries.removeValue(forKey: key)
    }
}
