import AppKit
import Foundation
import WebKit

// MARK: diag

/// The app's half of scripts/diag.py's trail (~/Library/Logs/Greenlight/app.jsonl, which diag.py reads when it's on
/// this machine): structured fields only. Strings must be short tokens (command names, enums); never text, names or paths.
enum Diag {
    static let url = URL(fileURLWithPath: (unittest || selftest) ? (NSTemporaryDirectory() + "greenlight-unittest-\(getpid())/app.jsonl")  // never the real trail
                         : uitest ? ((greenlightHome as NSString).expandingTildeInPath + "/diag/app.jsonl") : (NSHomeDirectory() + "/Library/Logs/Greenlight/app.jsonl"))
    static let run = String(format: "%08x", UInt32.random(in: 0...UInt32.max))
    static let v = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "unknown"
    static let q = DispatchQueue(label: "greenlight.diag")
    /// Cached file handle state accessed strictly on serial `Diag.q`.
    private final class WriterState {
        var fd: Int32 = -1
        var ino: UInt64 = 0
        var size: Int = 0
        var dirReady = false
        func closeFD() {
            if fd >= 0 { close(fd); fd = -1; ino = 0; size = 0 }
        }
        func ensureOpen(_ url: URL) -> Int32 {
            let path = url.path
            var st = stat()
            if fd >= 0 {
                if stat(path, &st) == 0 && st.st_ino == ino {
                    return fd
                }
                closeFD()
            }
            if !dirReady {
                try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                dirReady = true
            }
            let opened = open(path, O_WRONLY | O_APPEND | O_CREAT, 0o600)
            guard opened >= 0 else { return -1 }
            var fst = stat()
            if fstat(opened, &fst) == 0 {
                ino = fst.st_ino
                size = Int(fst.st_size)
            }
            fd = opened
            return opened
        }
        func rotateIfNeeded(_ url: URL) {
            guard size > 5 << 20 else { return }
            closeFD()
            let fm = FileManager.default, path = url.path
            for i in stride(from: 2, through: 1, by: -1) {
                try? fm.removeItem(atPath: "\(path).\(i + 1)")
                try? fm.moveItem(atPath: "\(path).\(i)", toPath: "\(path).\(i + 1)")
            }
            try? fm.moveItem(atPath: path, toPath: "\(path).1")
        }
    }
    /// Bounded 200-entry ring buffer of `js_error` events, avoiding repeated full-file reads of `app.jsonl`.
    struct JsErrorRing {
        static let cap = 200
        private(set) var items = [[String: Any]]()
        private(set) var seeded = false
        private(set) var diskReads = 0

        mutating func append(_ rec: [String: Any]) {
            items.append(rec)
            if items.count > Self.cap { items.removeFirst(items.count - Self.cap) }
        }

        mutating func snapshot(fallbackReader: () -> String?) -> [[String: Any]] {
            if !seeded {
                seeded = true
                diskReads += 1
                if let raw = fallbackReader(), !raw.isEmpty {
                    let diskItems: [[String: Any]] = raw.split(separator: "\n")
                        .filter { $0.contains("\"js_error\"") }
                        .suffix(Self.cap)
                        .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
                    if items.isEmpty {
                        items = diskItems
                    } else if !diskItems.isEmpty {
                        // Preserve prior-session disk entries ahead of in-session appends without duplicating identical ts+msg.
                        var merged = diskItems
                        let seen = Set(diskItems.compactMap { rec in (rec["ts"] as? Double).map { "\($0)|\(rec["where"] ?? "")" } })
                        for rec in items {
                            let key = (rec["ts"] as? Double).map { "\($0)|\(rec["where"] ?? "")" }
                            if let key, seen.contains(key) { continue }
                            merged.append(rec)
                        }
                        items = Array(merged.suffix(Self.cap))
                    }
                }
            }
            return items
        }

        mutating func reset() {
            items.removeAll()
            seeded = false
            diskReads = 0
        }
    }

    private static let keyPattern = "\\A[a-z][a-z0-9_]{0,31}\\z"
    private static let writer = WriterState()
    private final class JsErrorBox: @unchecked Sendable { var ring = JsErrorRing() }
    private static let jsErrors = JsErrorBox()

    /// Returns up to 200 recent `js_error` events from the in-memory ring buffer, falling back to reading `Diag.url` once if cold/empty.
    /// Must be called on `Diag.q`.
    static func recentJsErrorsOnQueue() -> [[String: Any]] {
        jsErrors.ring.snapshot { try? String(contentsOf: url, encoding: .utf8) }
    }

    static func resetJsErrorRingForTesting() {
        q.sync { jsErrors.ring.reset() }
    }

    static func jsErrorRingDiskReadsForTesting() -> Int {
        q.sync { jsErrors.ring.diskReads }
    }

    static func event(_ kind: String, _ f: [String: Any] = [:]) {
        var e: [String: Any] = ["ts": (Date().timeIntervalSince1970 * 1000).rounded() / 1000, "v": v, "comp": "app", "run": run,
                                "pid": Int(getpid()), "kind": kind]
        var dropped = 0
        for (k, x) in f {
            if x is NSNull { continue }
            guard k.range(of: keyPattern, options: .regularExpression) != nil else { dropped += 1; continue }
            if let s = x as? String {
                if k.hasSuffix("_h") {
                    if TelemetryGen.isValidHash(s) { e[k] = s } else { dropped += 1 }
                } else if k == "step" {
                    if TelemetryGen.steps.contains(s) { e[k] = s } else { dropped += 1 }
                } else if TelemetryGen.diagKeys.contains(k) && TelemetryGen.isValidToken(s) {
                    e[k] = s
                } else {
                    dropped += 1
                }
            }
            else if let n = x as? NSNumber { if n.doubleValue.isFinite { e[k] = n } else { dropped += 1 } }
            else { dropped += 1 }
        }
        if dropped > 0 { e["dropped"] = dropped }
        if let t = crumb(kind, f) { look.crumb(t, at: uptimeNs(), main: Thread.isMainThread) }
        let rec = e
        let isJsError = kind == "js_error"
        q.async {
            if isJsError { jsErrors.ring.append(rec) }
            guard JSONSerialization.isValidJSONObject(rec),
                  var d = try? JSONSerialization.data(withJSONObject: rec) else { return }
            d.append(10)
            writer.rotateIfNeeded(url)
            let fd = writer.ensureOpen(url)
            guard fd >= 0 else { return }
            let n = d.withUnsafeBytes { write(fd, $0.baseAddress, $0.count) }
            if n > 0 { writer.size += n }
        }
    }
    /// stderr's class (diag.py's names via contracts/telemetry.json), never its text.
    static func classify(_ s: String) -> String {
        if s.isEmpty { return "none" }
        // First: a full disk causes a script traceback (OSError: [Errno 28] No space left on device), so classify it before traceback.
        if let re = TelemetryGen.errorClasses.first(where: { $0.0 == "disk_full" })?.1,
           s.range(of: re, options: [.regularExpression, .caseInsensitive]) != nil { return "disk_full" }
        // Next: a script's own crash (PermissionError: …Permission denied) isn't ssh's auth
        if s.range(of: "Traceback", options: [.regularExpression, .caseInsensitive]) != nil { return "traceback" }
        for (c, re) in TelemetryGen.errorClasses
        where s.range(of: re, options: [.regularExpression, .caseInsensitive]) != nil { return c }
        return "other"
    }
    /// "dash.task" for "…/scripts/dash.py task …": allowlisted Greenlight scripts only, never dropped user filenames.
    /// `dash.py tree <op> …` is "dash.tree.<op>" for the ops the app sends (TelemetryGen.treeOps), so the tree tail
    /// can be told apart; any other word after `tree` stays out.
    static func verb(_ remote: String) -> String {
        guard let r = remote.range(of: TelemetryGen.scriptVerbPattern, options: .regularExpression) else { return "shell" }
        let v = remote[r].dropFirst(8).replacingOccurrences(of: ".py", with: "").replacingOccurrences(of: " ", with: ".")
        guard v == "dash.tree", let o = remote[r.upperBound...].range(of: #"^ [a-z][a-z-]{0,20}(?=\s|$)"#, options: .regularExpression),
              treeOps.contains(String(remote[o].dropFirst())) else { return v }
        return v + "." + remote[o].dropFirst()
    }
    static let treeOps = TelemetryGen.treeOps
    /// A launch marker a clean quit removes: still there at the next launch means the app crashed or was killed.
    static let marker = uitest
        ? ((greenlightHome as NSString).expandingTildeInPath + "/diag/running-\(ProcessInfo.processInfo.processIdentifier)")
        : (NSHomeDirectory() + "/Library/Logs/Greenlight/running-\(Bundle.main.bundleIdentifier ?? "app")")  // per app: dev copies relaunch on their own
    static func launched(host: String) {
        if FileManager.default.fileExists(atPath: marker) { event("prev_crash") }
        try? FileManager.default.createDirectory(atPath: (marker as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: marker, contents: Data(v.utf8))
        let os = ProcessInfo.processInfo.operatingSystemVersion
        event("app_start", ["macos": "\(os.majorVersion).\(os.minorVersion)", "host_kind": host.isEmpty || host == "local" ? "local" : "remote"])
        watchScreen()
        Thread.detachNewThread { watch() }
    }
    /// Returns false when a stalled main-thread ping occurred while the display was asleep (macOS App Nap),
    /// avoiding misreporting display-sleep throttling as interactive hangs.
    static func shouldReportHang(screenOnBefore: Bool, screenOnAfter: Bool) -> Bool {
        screenOnBefore && screenOnAfter
    }

    static var isScreenOn: Bool { look.isScreenOn }

    /// Pings the main thread every second while the screen is on: a reply later than 2s is a `hang`, recorded once it's back
    /// (one that never ends is a kill, which the next launch's prev_crash shows). Every 5 min a `sample` of memory and CPU,
    /// the app's and its WebKit helpers'. A hang's `secs` is awake time (`wall_secs` counts system sleep too), and it
    /// carries what main last said before it (the app active, a window visible, the screen on), the handler main was in when
    /// the watchdog noticed (`op`, `op_secs`: Diag.enter/leave), and the last breadcrumbs (`last`…).
    static func watch() {
        let t0 = Date()
        var lastCPU = cpu(), lastAt = t0, lastUp = uptimeNs(), lastMach = mach_absolute_time(), helperCPU = [Int32: UInt64](), n = 0
        while true {
            let sampling = (n + 1) % 300 == 0
            if look.isScreenOn || sampling {
                let sentUp = uptimeNs(), sentWall = monoNs(), back = DispatchSemaphore(value: 0)
                let screenAtSend = look.isScreenOn
                DispatchQueue.main.async {
                    MainActor.assumeIsolated {
                        look.seen(active: NSApp.isActive, visible: NSApp.windows.contains { $0.isVisible && $0.occlusionState.contains(.visible) },
                                  web: sampling ? webPids() : nil)
                    }
                    back.signal()
                }
                if back.wait(timeout: .now() + 2) == .timedOut {
                    // now, while main is stuck: once it's back, its handlers have unwound and its own events overwrite the crumbs
                    let before = look.snapshot(), seenAt = uptimeNs()
                    back.wait()
                    let afterScreenOn = look.isScreenOn
                    if shouldReportHang(screenOnBefore: screenAtSend && before.screenOn, screenOnAfter: afterScreenOn) {
                        var f = hangTiming(awakeNs: uptimeNs() - sentUp, wallNs: monoNs() - sentWall)
                        f.merge(before.crumbs.fields(hangAt: sentUp)) { a, _ in a }
                        f.merge(before.ops.fields(now: seenAt)) { a, _ in a }
                        f.merge(["active": before.active, "visible": before.visible, "screen_on": before.screenOn]) { a, _ in a }
                        event("hang", f)
                    }
                }
            }
            Thread.sleep(forTimeInterval: 1)
            n += 1
            if n % 300 == 0 {
                let c = cpu(), wall = Date().timeIntervalSince(lastAt), up = uptimeNs(), mach = mach_absolute_time()
                let web = look.snapshot().web
                var f: [String: Any] = ["rss_mb": rss() >> 20, "cpu_pct": ((c - lastCPU) / max(wall, 1) * 1000).rounded() / 10,
                                        "up_mins": Int(Date().timeIntervalSince(t0) / 60)]
                if let me = readProc(getpid()) { f["footprint_mb"] = Int(me.footprint >> 20) }
                let hs = readHelpers(web)
                f.merge(helperFields(hs, prevCPU: helperCPU, since: lastMach, awakeSecs: Double(up - lastUp) / 1e9)) { a, _ in a }
                event("sample", f)
                helperCPU = Dictionary(hs.map { ($0.pid, $0.cpuNs) }, uniquingKeysWith: { a, _ in a })
                lastCPU = c; lastAt = Date(); lastUp = up; lastMach = mach
            }
        }
    }
    static func cpu() -> Double {
        var r = rusage(); getrusage(RUSAGE_SELF, &r)
        return Double(r.ru_utime.tv_sec + r.ru_stime.tv_sec) + Double(r.ru_utime.tv_usec + r.ru_stime.tv_usec) / 1e6
    }
    static func rss() -> Int {
        var info = mach_task_basic_info()
        var count = mach_msg_type_number_t(MemoryLayout<mach_task_basic_info>.size / MemoryLayout<natural_t>.size)
        let kr = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) { task_info(mach_task_self_, task_flavor_t(MACH_TASK_BASIC_INFO), $0, &count) }
        }
        return kr == KERN_SUCCESS ? Int(info.resident_size) : 0
    }

    // MARK: hang attribution

    static func uptimeNs() -> UInt64 { clock_gettime_nsec_np(CLOCK_UPTIME_RAW) }  // stops while the system sleeps
    static func monoNs() -> UInt64 { clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) }  // keeps counting through sleep
    /// A hang's length from both clocks: `secs` awake, `wall_secs` with any system sleep in it, `slept` when they differ by over 1 s.
    static func hangTiming(awakeNs: UInt64, wallNs: UInt64) -> [String: Any] {
        let awake = Double(awakeNs) / 1e9, wall = Double(max(wallNs, awakeNs)) / 1e9
        return ["secs": (awake * 10).rounded() / 10, "wall_secs": (wall * 10).rounded() / 10, "slept": wall - awake > 1]
    }
    /// An event's breadcrumb: a user action's command or an RPC's verb (`ssh_exit` lands just before its onExit runs on main).
    static func crumb(_ kind: String, _ f: [String: Any]) -> String? {
        switch kind {
        case "action": return (f["cmd"] as? String).map { "action:" + $0 }
        case "ssh_exit": return (f["verb"] as? String).map { "rpc:" + $0 }
        case "floor": return (f["to"] as? String).map { "floor:" + $0 }
        default: return nil
        }
    }
    /// The last few breadcrumbs, oldest first, each with the uptime (ns) it happened at and whether main recorded it.
    struct Crumbs {
        static let cap = 3
        private(set) var items: [(token: String, at: UInt64, main: Bool)] = []
        mutating func add(_ token: String, at: UInt64, main: Bool) {
            items.append((token, at, main))
            if items.count > Crumbs.cap { items.removeFirst(items.count - Crumbs.cap) }
        }
        /// A hang's context: `last` the newest, `last2` and `last3` older, and `last_ago` the seconds from `last` to the ping that
        /// found the hang (negative: main recorded it after the ping went out, so it's the work in flight). A crumb from another
        /// thread after the ping (an RPC exiting while main was stuck) can't be the cause, so it's left out.
        func fields(hangAt: UInt64) -> [String: Any] {
            let before = items.filter { $0.main || $0.at <= hangAt }
            var f = [String: Any]()
            for (i, c) in before.reversed().enumerated() { f[i == 0 ? "last" : "last\(i + 1)"] = c.token }
            if let last = before.last { f["last_ago"] = (Double(Int64(bitPattern: hangAt &- last.at)) / 1e8).rounded() / 10 }
            return f
        }
    }
    /// The main-thread handlers running now, outermost first, each with the uptime (ns) it began: Diag.enter pushes, leave pops,
    /// so a nested one (the stream's onLine → dashFrame) gives the outer back when it returns.
    struct Ops {
        private(set) var items: [(token: String, at: UInt64)] = []
        mutating func push(_ token: String, at: UInt64) { items.append((token, at)) }
        mutating func pop() { _ = items.popLast() }
        /// A hang's `op`: the innermost handler when the watchdog noticed, and `op_secs` how long main had been in it by then
        /// (small: main was busy with many short items, not one stuck call). None running: no `op`, main was stuck elsewhere
        /// (AppKit, WebKit, an unwrapped callback). A handler in a nested run loop (a save panel's runModal) stays on the stack, so
        /// `op_secs` far above the hang's `secs` means it was already there, not that it is the stall.
        func fields(now: UInt64) -> [String: Any] {
            guard let top = items.last else { return [:] }
            return ["op": top.token, "op_secs": (Double(now &- min(top.at, now)) / 1e8).rounded() / 10]
        }
    }
    /// Marks main entering a handler (`token`: a short name, a bridge's `cmd`, an RPC's verb) until the matching leave(); use
    /// `Diag.enter(t); defer { Diag.leave() }`. Main thread only (off main both do nothing, so they stay paired): a lock and a push.
    static func enter(_ token: String) { if Thread.isMainThread { look.enter(token, at: uptimeNs()) } }
    static func leave() { if Thread.isMainThread { look.leave() } }
    /// What the watchdog reads while main is stuck: the handlers main is in, the breadcrumbs, and what main said at its last ping (the WebContent pids
    /// on a sample's round). Lock-guarded: events come from any thread.
    final class Look: @unchecked Sendable {
        private let lock = NSLock()
        private var crumbs = Crumbs(), ops = Ops(), active = false, visible = false, screenOn = true, web: WebPids?
        func crumb(_ t: String, at: UInt64, main: Bool) { lock.withLock { crumbs.add(t, at: at, main: main) } }
        func enter(_ t: String, at: UInt64) { lock.withLock { ops.push(t, at: at) } }
        func leave() { lock.withLock { ops.pop() } }
        func seen(active a: Bool, visible v: Bool, web w: WebPids?) {
            lock.withLock { active = a; visible = v; if let w { web = w } }
        }
        func screen(on: Bool) { lock.withLock { screenOn = on } }
        var isScreenOn: Bool { lock.withLock { screenOn } }
        func snapshot() -> (crumbs: Crumbs, ops: Ops, active: Bool, visible: Bool, screenOn: Bool, web: WebPids?) {
            lock.withLock { (crumbs, ops, active, visible, screenOn, web) }
        }
    }
    static let look = Look()
    /// The screen's sleep and wake, for a hang's `screen_on` (NSWorkspace posts them on its own center).
    static func watchScreen() {
        let nc = NSWorkspace.shared.notificationCenter
        nc.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: nil) { _ in look.screen(on: false) }
        nc.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: nil) { _ in look.screen(on: true) }
    }

    // MARK: WebKit helpers in the sample

    /// Every WKWebView's WebContent pid with its page, and the GPU process's pid: WebKit's `_webProcessIdentifier` and
    /// `_gpuProcessIdentifier` (SPI, so asked only when the view answers to them; without them the sample has no helper fields).
    struct WebPids { var web: [Int32: String] = [:]; var gpu: Int32? }
    @MainActor static func webPids() -> WebPids {
        var out = WebPids()
        for w in webs.allObjects {
            if let pid = spiPid(w, "_webProcessIdentifier"), out.web[pid] == nil { out.web[pid] = page(w.url) }
            if out.gpu == nil { out.gpu = spiPid(w, "_gpuProcessIdentifier") }
        }
        return out
    }
    /// Every web view the app made (dashboard, terminal, stage), held weakly: one hidden or out of its window still has a
    /// WebContent. Main thread only.
    nonisolated(unsafe) static let webs = NSHashTable<WKWebView>.weakObjects()
    static func track(_ w: WKWebView) { webs.add(w) }
    @MainActor static func spiPid(_ w: WKWebView, _ key: String) -> Int32? {
        guard w.responds(to: NSSelectorFromString(key)), let n = w.value(forKey: key) as? NSNumber, n.int32Value > 0 else { return nil }
        return n.int32Value
    }
    /// A web view's page as a token: the bundled page it shows, else "other".
    static func page(_ url: URL?) -> String {
        let name = url?.lastPathComponent ?? ""
        return ["dashboard.html": "dashboard", "terminal.html": "terminal", "stage.html": "stage"][name] ?? "other"
    }
    /// One process's footprint (bytes), CPU so far (ns) and start (mach time): proc_pid_rusage, which our own helpers answer
    /// without an entitlement. Its times are mach ticks (24 MHz on arm64), so they're scaled to ns.
    static func readProc(_ pid: Int32) -> (footprint: UInt64, cpuNs: UInt64, start: UInt64)? {
        var ri = rusage_info_v4()
        let rc = withUnsafeMutablePointer(to: &ri) {
            $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { proc_pid_rusage(pid, RUSAGE_INFO_V4, $0) }
        }
        guard rc == 0 else { return nil }
        return (ri.ri_phys_footprint, machNs(ri.ri_user_time &+ ri.ri_system_time), ri.ri_proc_start_abstime)
    }
    static let timebase: mach_timebase_info_data_t = { var t = mach_timebase_info_data_t(); mach_timebase_info(&t); return t }()
    static func machNs(_ ticks: UInt64) -> UInt64 {
        timebase.numer == timebase.denom ? ticks : UInt64(Double(ticks) * Double(timebase.numer) / Double(max(timebase.denom, 1)))
    }
    struct Helper: Equatable { var pid: Int32; var gpu: Bool; var page: String; var footprint: UInt64; var cpuNs: UInt64; var start: UInt64 }
    static func readHelpers(_ w: WebPids?) -> [Helper] {
        guard let w else { return [] }
        let all = w.web.map { ($0.key, false, $0.value) } + (w.gpu.map { [($0, true, "")] } ?? [])
        return all.compactMap { pid, gpu, page in
            readProc(pid).map { Helper(pid: pid, gpu: gpu, page: page, footprint: $0.footprint, cpuNs: $0.cpuNs, start: $0.start) }
        }
    }
    /// The sample's helper fields: WebContent count, footprint sum and max (with the max's `page`), and CPU % over the awake
    /// time since the last sample; the GPU process's footprint and CPU %. A pid the last sample didn't read counts all its CPU
    /// only when it started since then (`since`, mach time); older, its CPU before the window is unknown, so it adds none.
    static func helperFields(_ hs: [Helper], prevCPU: [Int32: UInt64], since: UInt64, awakeSecs: Double) -> [String: Any] {
        func used(_ h: Helper) -> Double {
            if let p = prevCPU[h.pid], p <= h.cpuNs { return Double(h.cpuNs - p) }
            return h.start >= since ? Double(h.cpuNs) : 0
        }
        func pct(_ ns: Double) -> Double { (ns / 1e9 / max(awakeSecs, 1) * 1000).rounded() / 10 }
        var f = [String: Any]()
        let wc = hs.filter { !$0.gpu }
        if let top = wc.max(by: { $0.footprint < $1.footprint }) {
            f["wc_n"] = wc.count
            f["wc_mb"] = Int(wc.reduce(0) { $0 + $1.footprint } >> 20)
            f["wc_max_mb"] = Int(top.footprint >> 20)
            f["page"] = top.page
            f["wc_cpu_pct"] = pct(wc.reduce(0) { $0 + used($1) })
        }
        if let g = hs.first(where: \.gpu) { f["gpu_mb"] = Int(g.footprint >> 20); f["gpu_cpu_pct"] = pct(used(g)) }
        return f
    }
}
