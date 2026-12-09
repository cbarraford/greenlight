import Foundation

// MARK: diag

/// The app's half of scripts/diag.py's trail (~/Library/Logs/Greenlight/app.jsonl, which diag.py reads when it's on
/// this machine): structured fields only. Strings must be short tokens (command names, enums); never text, names or paths.
enum Diag {
    static let url = URL(fileURLWithPath: unittest ? (NSTemporaryDirectory() + "greenlight-unittest-\(getpid())/app.jsonl")  // never the real trail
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
    private static let writer = WriterState()
    static func event(_ kind: String, _ f: [String: Any] = [:]) {
        var e: [String: Any] = ["ts": (Date().timeIntervalSince1970 * 1000).rounded() / 1000, "v": v, "comp": "app", "run": run,
                                "pid": Int(getpid()), "kind": kind]
        var dropped = 0
        for (k, x) in f {
            if let s = x as? String { if s.range(of: #"^[A-Za-z0-9_.:+-]{1,64}$"#, options: .regularExpression) != nil { e[k] = s } else { dropped += 1 } }
            else if let n = x as? NSNumber { if n.doubleValue.isFinite { e[k] = n } else { dropped += 1 } }
            else if !(x is NSNull) { dropped += 1 }
        }
        if dropped > 0 { e["dropped"] = dropped }
        let rec = e
        q.async {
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
    /// stderr's class (diag.py's names where they match), never its text.
    static func classify(_ s: String) -> String {
        for (re, c) in [("Traceback", "traceback"),  // first: a script's own crash (PermissionError: …Permission denied) isn't ssh's auth
                        ("Permission denied|publickey|Host key verification", "auth"), ("timed out|Timeout", "timeout"),
                        ("Could not resolve|Connection refused|No route to host|Network is unreachable|Connection reset|closed by remote", "network"),
                        ("command not found|No such file", "not_found"), ("rate limit|429", "rate_limit")]
        where s.range(of: re, options: [.regularExpression, .caseInsensitive]) != nil { return c }
        return s.isEmpty ? "none" : "other"
    }
    /// "dash.task" for "…/scripts/dash.py task …": allowlisted Greenlight scripts only, never dropped user filenames.
    static func verb(_ remote: String) -> String {
        guard let r = remote.range(of: #"scripts/(dash|chat|greenlight|auto|autonomy|decide|decisions|dwim|diag|orchestrate|adopt|cleanup|lifestage|blocking|audit)\.py( [a-z][\w-]{0,20})?"#, options: .regularExpression) else { return "shell" }
        return remote[r].dropFirst(8).replacingOccurrences(of: ".py", with: "").replacingOccurrences(of: " ", with: ".")
    }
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
        Thread.detachNewThread { watch() }
    }
    /// Pings the main thread every second: a reply later than 2s is a `hang`, recorded once it's back
    /// (one that never ends is a kill, which the next launch's prev_crash shows). Every 5 min a `sample` of memory and CPU.
    static func watch() {
        let t0 = Date()
        var lastCPU = cpu(), lastAt = t0, n = 0
        while true {
            let sent = Date(), back = DispatchSemaphore(value: 0)
            DispatchQueue.main.async { back.signal() }
            if back.wait(timeout: .now() + 2) == .timedOut {
                back.wait()
                event("hang", ["secs": (Date().timeIntervalSince(sent) * 10).rounded() / 10])
            }
            Thread.sleep(forTimeInterval: 1)
            n += 1
            if n % 300 == 0 {
                let c = cpu(), wall = Date().timeIntervalSince(lastAt)
                event("sample", ["rss_mb": rss() >> 20, "cpu_pct": ((c - lastCPU) / max(wall, 1) * 1000).rounded() / 10,
                                 "up_mins": Int(Date().timeIntervalSince(t0) / 60)])
                lastCPU = c; lastAt = Date()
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
}

