import AppKit
import CryptoKit
import Foundation
import Network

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

    let name: String
    private var slots = [String: [Slot]]()
    private var lastFail = [String: Date]()
    private var nextId = 0
    private var primaryHost = ""
    private var wakeObs: NSObjectProtocol?
    private var netMonitor: NWPathMonitor?
    private var lastPathSummary: String?
    private var swept = false
    var onRetire: () -> Void = {}

    init(name: String) {
        self.name = name
    }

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

    static func socketPath(dir: String, pool: String, host: String, devArgs: [String], slotId: Int, pid: pid_t = getpid()) -> String {
        let key = ([host] + devArgs).joined(separator: "\0")
        let digest = Data(SHA256.hash(data: Data(key.utf8))).prefix(6).map { String(format: "%02x", $0) }.joined()
        return "\(dir)/\(pid)-\(pool)-\(digest)-\(slotId).sock"  // ~47 bytes, well under macOS 104-byte sun_path limit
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

    /// Tight keepalive/timeout args shared by direct (`remoteArgv`) and muxed (`rpcArgs`) SSH RPCs.
    static let rpcKeepaliveArgs = [
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
    ]

    /// Non-TTY slave args for short-lived `ssh()` RPCs over a warm ControlMaster.
    static func rpcArgs(host: String, sockPath: String, devArgs: [String] = [], remoteCmd: String) -> [String] {
        ["-T", "-S", sockPath, "-o", "ControlMaster=no", "-o", "ControlPersist=no"]
        + rpcKeepaliveArgs + devArgs + ["--", host, remoteCmd]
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
        guard !uitest && (!unittest || sshtest) && !isLocalHost(targetHost) else { return }
        let existing = slots[targetHost] ?? []
        if existing.contains(where: { ($0.state == .ready && $0.activePanes < Self.maxPanesPerMaster && Self.socketReady($0.sockPath)) || $0.state == .starting }) { return }
        if let failedAt = lastFail[targetHost], Date().timeIntervalSince(failedAt) < Self.failCooldown { return }
        startSlot(for: targetHost)
    }

    func acquire(host targetHost: String) -> Slot? {
        guard !uitest && (!unittest || sshtest) && !isLocalHost(targetHost) else { return nil }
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
        let sock = Self.socketPath(dir: dir, pool: name, host: targetHost, devArgs: devArgs, slotId: nextId)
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
