import AppKit
import CryptoKit
import Foundation
import Network
import WebKit

/// A pseudo-terminal child process, for the T orb's terminal.
final class Pty {
    private(set) var pid: pid_t = 0, exe = ""  // exe: what it runs (--uitest's state: never a real ssh in a fixture)
    private var fd: Int32 = -1, src: DispatchSourceRead?
    private let writeQ = DispatchQueue(label: "greenlight.pty.write")
    private let readQ = DispatchQueue(label: "greenlight.pty.read", qos: .userInteractive)
    var onOutput: (Data) -> Void = { _ in }
    /// Optional off-main base64 callback invoked on MainActor with already-encoded PTY output (skips MainActor base64 work).
    var onOutputBase64: ((String) -> Void)?
    var onExit: (Int32) -> Void = { _ in }  // the exit status: 255 is ssh's "couldn't connect / connection lost"

    /// Environment for PTY children and SSH mux masters: ensures Homebrew/local/Nix bins are on PATH without spawning a login shell.
    static func ptyEnv() -> [String: String] {
        let home = NSHomeDirectory()
        var env = ProcessInfo.processInfo.environment
        env["TERM"] = "xterm-256color"; env["COLORTERM"] = "truecolor"; env["TERM_PROGRAM"] = "Greenlight"
        let extra = ["\(home)/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
                     "/nix/var/nix/profiles/default/bin", "\(home)/.nix-profile/bin"]
        let cur = (env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin").split(separator: ":").map(String.init)
        let prefix = extra.filter { !cur.contains($0) }
        env["PATH"] = (prefix + cur).joined(separator: ":")
        if env["LANG"] == nil && env["LC_ALL"] == nil && env["LC_CTYPE"] == nil { env["LANG"] = "en_US.UTF-8" }
        return env
    }

    /// Runs `exe` directly on a pseudo-terminal without wrapping in a login shell.
    func start(cols: Int, rows: Int, exe: String, args: [String], cwd: String? = nil, argv0: String? = nil) {
        guard pid == 0 else { return }
        self.exe = exe
        let dir = cwd ?? NSHomeDirectory()
        let env = Self.ptyEnv()
        // Everything the child needs is built before the fork: after it, the child only chdirs and execs (async-signal-safe).
        let cDir = strdup(dir), cExe = strdup(exe)
        let argv = [strdup(argv0 ?? exe)] + args.map { strdup($0) } + [nil]
        let envp = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
        defer { free(cDir); free(cExe); argv.forEach { free($0) }; envp.forEach { free($0) } }
        var ws = winsize(ws_row: UInt16(min(max(rows, 2), Int(UInt16.max))), ws_col: UInt16(min(max(cols, 10), Int(UInt16.max))), ws_xpixel: 0, ws_ypixel: 0)
        var master: Int32 = -1
        let p = forkpty(&master, nil, nil, &ws)
        if p == 0 {
            if let cDir { _ = chdir(cDir) }
            if let cExe { execve(cExe, argv, envp) }
            _exit(127)
        }
        guard p > 0 else { return }
        let fl = fcntl(master, F_GETFL)
        if fl >= 0 { _ = fcntl(master, F_SETFL, fl | O_NONBLOCK) }
        pid = p; fd = master
        let s = DispatchSource.makeReadSource(fileDescriptor: master, queue: readQ)
        s.setEventHandler { [weak self] in
            guard let self else { return }
            var combined = Data()
            var buf = [UInt8](repeating: 0, count: 16384)
            var eof = false
            while combined.count < 65536 {
                let n = Darwin.read(master, &buf, buf.count)
                if n > 0 {
                    combined.append(contentsOf: buf[0..<n])
                    if n < buf.count { break }
                    continue
                }
                if n < 0 && errno == EINTR { continue }
                if n < 0 && errno == EAGAIN { break }
                eof = true
                break
            }
            if !combined.isEmpty {
                let data = combined
                let b64: String? = self.onOutputBase64 != nil ? data.base64EncodedString() : nil
                DispatchQueue.main.async { [weak self] in
                    guard let self else { return }
                    if let b64, let cb = self.onOutputBase64 { cb(b64) } else { self.onOutput(data) }
                }
                if !eof { return }
            }
            guard eof else { return }
            s.cancel()
            DispatchQueue.main.async { [weak self] in
                guard let self, self.fd == master else { return }
                let child = self.pid
                self.pid = 0; self.src = nil; self.fd = -1
                guard child > 0 else { return }
                DispatchQueue.global(qos: .utility).async {
                    var st: Int32 = 0
                    var r: pid_t = -1
                    repeat { r = waitpid(child, &st, 0) } while r < 0 && errno == EINTR
                    let code: Int32 = r == child ? ((st & 0x7f) == 0 ? (st >> 8) & 0xff : 128 + (st & 0x7f)) : -1
                    DispatchQueue.main.async { self.onExit(code) }
                }
            }
        }
        s.setCancelHandler { [writeQ] in writeQ.async { close(master) } }
        s.resume(); src = s
    }

    /// `cmd`: run via `/bin/sh -c` (fast, no login profile overhead; tmux spawns the user's login shell inside); nil: plain login shell.
    func start(cols: Int, rows: Int, cmd: String? = nil) {
        if let cmd {
            start(cols: cols, rows: rows, exe: "/bin/sh", args: ["-c", cmd])
            return
        }
        let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
        start(cols: cols, rows: rows, exe: shell, args: [], argv0: "-" + (shell as NSString).lastPathComponent)
    }
    func write(_ text: String) {
        let curFd = fd
        guard curFd >= 0 else { return }
        let bytes = Array(text.utf8)
        writeQ.async { [weak self] in
            guard let self, self.fd == curFd else { return }
            var off = 0
            while off < bytes.count {
                let n = bytes.withUnsafeBytes { ptr in Darwin.write(curFd, ptr.baseAddress!.advanced(by: off), bytes.count - off) }
                if n > 0 { off += n; continue }
                if n < 0 && errno == EINTR { continue }
                if n < 0 && errno == EAGAIN {
                    var pfd = pollfd(fd: curFd, events: Int16(POLLOUT), revents: 0)
                    // A suspended reader can resume well after two seconds. Keep the
                    // tail ahead of subsequent keys, but stop promptly on pane close.
                    let result = poll(&pfd, 1, 250)
                    guard self.fd == curFd else { return }
                    if result == 0 || (result < 0 && errno == EINTR) || (result > 0 && (pfd.revents & Int16(POLLOUT)) != 0) { continue }
                }
                break
            }
        }
    }
    func resize(cols: Int, rows: Int) {
        guard fd >= 0 else { return }
        var ws = winsize(ws_row: UInt16(min(max(rows, 2), Int(UInt16.max))), ws_col: UInt16(min(max(cols, 10), Int(UInt16.max))), ws_xpixel: 0, ws_ypixel: 0)
        _ = ioctl(fd, TIOCSWINSZ, &ws)
    }
    func stop() {
        let child = pid
        guard child > 0 else { return }
        pid = 0; src?.cancel(); src = nil; fd = -1
        kill(child, SIGHUP)
        DispatchQueue.global(qos: .utility).async {
            var st: Int32 = 0
            for _ in 0..<20 {
                let r = waitpid(child, &st, WNOHANG)
                if r == child || (r < 0 && errno == ECHILD) { return }
                usleep(50_000)
            }
            kill(child, SIGKILL)
            var r: pid_t = -1
            repeat { r = waitpid(child, &st, 0) } while r < 0 && errno == EINTR
        }
    }
}

/// App-owned, health-checked SSH ControlMaster pool per host (main-thread only).
/// Multiplexes terminal pane SSH channels so new tabs skip TCP/KEX/auth/PAM (~15–50ms vs ~600–1200ms),
/// while staying immune to wedged masters: private per-PID sockets, aggressive keepalive (5s×2),
/// MaxSessions headroom (8 panes/master), sleep/wake & network retirement, and clean quit teardown.
final class SshMux {
    enum State { case starting, ready, draining, dead }
    final class Slot {
        let id: Int, host: String, devArgs: [String], sockPath: String
        var proc: Process?, state: State = .starting, activePanes = 0
        var pollTimer: DispatchSourceTimer?, startedAt = Date()
        init(id: Int, host: String, devArgs: [String], sockPath: String) {
            self.id = id; self.host = host; self.devArgs = devArgs; self.sockPath = sockPath
        }
    }

    static let maxPanesPerMaster = 8   // leaves headroom under OpenSSH sshd's default MaxSessions=10
    static let prewarmThreshold = 6    // warm next slot before active slot hits cap
    static let failCooldown: TimeInterval = 5
    static let readyTimeout: TimeInterval = 15

    private var slots = [String: [Slot]]()
    private var lastFail = [String: Date]()
    private var nextId = 0
    private var primaryHost = ""
    private var wakeObs: NSObjectProtocol?
    private var netMonitor: NWPathMonitor?
    private var lastPathSummary: String?
    private var swept = false
    var onRetire: () -> Void = {}

    static func socketDir() -> String? {
        let dir = "/tmp/gl-mux-\(getuid())"
        let fm = FileManager.default
        if !fm.fileExists(atPath: dir) {
            do { try fm.createDirectory(atPath: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700]) }
            catch { return nil }
        }
        guard let attrs = try? fm.attributesOfItem(atPath: dir),
              attrs[.type] as? FileAttributeType == .typeDirectory,
              (attrs[.ownerAccountID] as? NSNumber)?.uint32Value == getuid() else { return nil }
        try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir)
        return dir
    }

    static func socketPath(dir: String, host: String, devArgs: [String], slotId: Int, pid: pid_t = getpid()) -> String {
        let key = ([host] + devArgs).joined(separator: "\0")
        let digest = Data(SHA256.hash(data: Data(key.utf8))).prefix(6).map { String(format: "%02x", $0) }.joined()
        return "\(dir)/\(pid)-\(digest)-\(slotId).sock"  // ~42 bytes, well under macOS 104-byte sun_path limit
    }

    static func socketReady(_ path: String) -> Bool {
        (try? FileManager.default.attributesOfItem(atPath: path))?[.type] as? FileAttributeType == .typeSocket
    }

    static func masterArgs(host: String, sockPath: String, devArgs: [String]) -> [String] {
        ["-N", "-M", "-S", sockPath,
         "-o", "ControlPersist=no", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes",
         "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"] + devArgs + ["--", host]
    }

    static func slaveArgs(host: String, sockPath: String, devArgs: [String] = [], remoteCmd: String) -> [String] {
        ["-qt", "-S", sockPath, "-o", "ControlMaster=no", "-o", "ControlPersist=no",
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"] + devArgs + ["--", host, remoteCmd]
    }

    /// Non-TTY slave args for short-lived `ssh()` RPCs over a warm ControlMaster.
    static func rpcArgs(host: String, sockPath: String, devArgs: [String] = [], remoteCmd: String) -> [String] {
        ["-T", "-S", sockPath, "-o", "ControlMaster=no", "-o", "ControlPersist=no",
         "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30"] + devArgs + ["--", host, remoteCmd]
    }

    /// ConnectTimeout bounds a connect on a dead route (wake, roam) at 10 s instead of macOS's 75 s TCP keepinit,
    /// so the exit 255 reaches the page's reconnect backoff (terminal.html `exited`), which may land on the bridge.
    static func directArgs(host: String, devArgs: [String], remoteCmd: String) -> [String] {
        ["-qt", "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ConnectTimeout=10",
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"] + devArgs + ["--", host, remoteCmd]
    }

    private func sweepStaleSockets(in dir: String) {
        guard !swept else { return }
        swept = true
        let me = getpid()
        for name in (try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [] where name.hasSuffix(".sock") {
            if let dash = name.firstIndex(of: "-"), let pid = pid_t(name[..<dash]), pid > 0, pid != me,
               kill(pid, 0) != 0 && errno == ESRCH {
                unlink("\(dir)/\(name)")
            }
        }
    }

    func startObservers(primaryHost h: String) {
        primaryHost = h
        if wakeObs == nil {
            wakeObs = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
            ) { [weak self] _ in self?.retireAll() }
        }
        if netMonitor == nil {
            let m = NWPathMonitor()
            m.pathUpdateHandler = { [weak self] path in
                guard let self else { return }
                let ifaces = path.availableInterfaces.map { "\($0.name):\($0.type)" }.sorted().joined(separator: ",")
                let summary = "\(path.status)|\(ifaces)"
                if self.lastPathSummary == nil { self.lastPathSummary = summary; return }
                guard summary != self.lastPathSummary else { return }
                self.lastPathSummary = summary
                if path.status == .satisfied { self.retireAll() }
            }
            m.start(queue: .main)
            netMonitor = m
        }
    }

    func warm(_ targetHost: String) {
        guard !uitest && !unittest && !isLocalHost(targetHost) else { return }
        let existing = slots[targetHost] ?? []
        if existing.contains(where: { ($0.state == .ready && $0.activePanes < Self.maxPanesPerMaster && Self.socketReady($0.sockPath)) || $0.state == .starting }) { return }
        if let failedAt = lastFail[targetHost], Date().timeIntervalSince(failedAt) < Self.failCooldown { return }
        startSlot(for: targetHost)
    }

    func acquire(host targetHost: String) -> Slot? {
        guard !uitest && !unittest && !isLocalHost(targetHost) else { return nil }
        for s in (slots[targetHost] ?? []) where s.state == .ready && !Self.socketReady(s.sockPath) {
            if s.activePanes > 0 { s.state = .draining } else { teardown(s) }
        }
        let ready = (slots[targetHost] ?? []).filter {
            $0.state == .ready && $0.activePanes < Self.maxPanesPerMaster && Self.socketReady($0.sockPath)
        }
        if let pick = ready.min(by: { $0.activePanes < $1.activePanes }) {
            pick.activePanes += 1
            let allWarm = (slots[targetHost] ?? []).filter { $0.state == .ready || $0.state == .starting }
            if allWarm.allSatisfy({ $0.state == .ready && $0.activePanes >= Self.prewarmThreshold }) {
                startSlot(for: targetHost)
            }
            return pick
        }
        warm(targetHost)
        return nil
    }

    func release(_ slot: Slot) {
        slot.activePanes = max(0, slot.activePanes - 1)
        if slot.state == .draining && slot.activePanes == 0 {
            teardown(slot)
        }
    }

    func fail(_ slot: Slot) {
        lastFail[slot.host] = Date()
        if slot.activePanes > 0 {
            slot.pollTimer?.cancel(); slot.pollTimer = nil
            slot.state = .draining
        } else {
            teardown(slot)
        }
    }

    /// Retires pre-wake / pre-roam masters for NEW tabs without interrupting healthy live tabs:
    /// idle masters are torn down immediately; busy ones drain and close once their panes exit (or ServerAlive kills them).
    func retireAll() {
        lastFail.removeAll()
        for list in slots.values {
            for s in list {
                if s.activePanes == 0 { teardown(s) }
                else if s.state == .ready || s.state == .starting {
                    s.pollTimer?.cancel(); s.pollTimer = nil
                    s.state = .draining
                }
            }
        }
        if !primaryHost.isEmpty { warm(primaryHost) }
        onRetire()
    }

    func stopAll() {
        netMonitor?.cancel(); netMonitor = nil
        if let o = wakeObs { NSWorkspace.shared.notificationCenter.removeObserver(o); wakeObs = nil }
        for list in slots.values {
            for s in list { teardown(s) }
        }
        slots.removeAll()
    }

    private func startSlot(for targetHost: String) {
        guard let dir = Self.socketDir() else { return }
        sweepStaleSockets(in: dir)
        nextId += 1
        let devArgs = devSsh(targetHost)
        let sock = Self.socketPath(dir: dir, host: targetHost, devArgs: devArgs, slotId: nextId)
        unlink(sock)
        let slot = Slot(id: nextId, host: targetHost, devArgs: devArgs, sockPath: sock)
        let p = Process()
        p.executableURL = URL(fileURLWithPath: sshBin)
        p.arguments = Self.masterArgs(host: targetHost, sockPath: sock, devArgs: devArgs)
        p.environment = Pty.ptyEnv()
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        p.terminationHandler = { [weak self, weak slot] _ in
            DispatchQueue.main.async {
                guard let self, let slot else { return }
                self.slotExited(slot)
            }
        }
        do { try p.run() } catch {
            lastFail[targetHost] = Date()
            return
        }
        slot.proc = p
        slots[targetHost, default: []].append(slot)
        let t = DispatchSource.makeTimerSource(queue: .main)
        t.schedule(deadline: .now() + .milliseconds(25), repeating: .milliseconds(25))
        t.setEventHandler { [weak self, weak slot] in
            guard let self, let slot else { return }
            guard slot.state == .starting, slot.proc?.isRunning == true else {
                slot.pollTimer?.cancel(); slot.pollTimer = nil; return
            }
            if Self.socketReady(slot.sockPath) {
                slot.state = .ready
                slot.pollTimer?.cancel(); slot.pollTimer = nil
                self.lastFail[slot.host] = nil
            } else if Date().timeIntervalSince(slot.startedAt) >= Self.readyTimeout {
                self.fail(slot)
            }
        }
        slot.pollTimer = t
        t.resume()
    }

    private func slotExited(_ slot: Slot) {
        let wasStarting = slot.state == .starting
        slot.pollTimer?.cancel(); slot.pollTimer = nil
        slot.state = .dead; slot.proc = nil
        unlink(slot.sockPath)
        slots[slot.host]?.removeAll { $0 === slot }
        if wasStarting { lastFail[slot.host] = Date() }
    }

    private func teardown(_ slot: Slot) {
        slot.pollTimer?.cancel(); slot.pollTimer = nil
        slot.state = .dead
        if let p = slot.proc, p.isRunning { p.terminate() }
        slot.proc = nil
        unlink(slot.sockPath)
        slots[slot.host]?.removeAll { $0 === slot }
    }
}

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
        init(host: String, proc: Process, inHandle: FileHandle, reader: PipeReader) {
            self.host = host; self.proc = proc; self.inHandle = inHandle; self.reader = reader
        }
        func send(_ obj: [String: Any]) {
            guard !closed, JSONSerialization.isValidJSONObject(obj),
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

    static func hostKey(_ h: String) -> String { isLocalHost(h) ? "local" : h }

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
                                    "tmux_mark": "\u{1b}]6973;greenlight-tmux\u{07}", "run_mark": "\u{1b}]6973;greenlight-run\u{07}"])
                            if let hint = self.lastWarm[b.host] { b.send(hint) }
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
        return true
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

    func fail(host targetHost: String, exceptPane: String? = nil) {
        let key = Self.hostKey(targetHost)
        guard let b = bridges.removeValue(forKey: key) else { return }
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
        for b in bridges.values { b.shutdown() }
        for b in draining { b.shutdown() }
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

