import AppKit
import Combine
import Foundation

/// Supervises the outbound Mac pull-worker (`scripts/tryout_worker.py`) and manages `~/.greenlight-tryout/host-policy.json`.
/// Connects outbound over this Mac's existing SSH route to the Greenlight host so Remote Login never needs to be enabled.
final class TestHostWorker: ObservableObject {
    static let shared = TestHostWorker()
    static let sensorRefreshTimer = Timer.publish(every: 15, on: .main, in: .common).autoconnect()

    static let guiStart = "03:00"
    static let guiEnd = "08:30"
    static let wakeApplyCommand = "sudo pmset repeat wakeorpoweron MTWRFSU 02:58:00"
    static let wakeCheckCommand = "pmset -g sched"
    static let wakeCancelCommand = "sudo pmset repeat cancel"

    @Published var acPower: Bool = true
    @Published var screenLocked: Bool = false
    @Published var running: Bool = false
    @Published var lastError: String = ""
    @Published var policyWriteError: String = ""
    @Published var guiStartText: String = TestHostWorker.guiStart
    @Published var guiEndText: String = TestHostWorker.guiEnd
    @Published var copiedWakeCommand: Bool = false
    @Published var showWakeCommands: Bool = false

    private var proc: Process?
    private var errPipe: Pipe?
    private var restartWork: DispatchWorkItem?
    private var killFallbackWork: DispatchWorkItem?
    private var backoffSecs: TimeInterval = 2
    private var startedAt: Date?
    private var wantRunning = false
    private var currentServer = ""
    private var copiedResetWork: DispatchWorkItem?
    private let sensorQ = DispatchQueue(label: "dev.greenlight.testhost.sensors", qos: .utility)

    init() {}

    /// Policy file path (`~/.greenlight-tryout/host-policy.json` in production; isolated tempdir under tests).
    /// Test isolation always takes precedence over `GREENLIGHT_TRYOUT_POLICY` so tests never touch a real policy file.
    static func defaultPolicyURL(
        env: [String: String] = ProcessInfo.processInfo.environment,
        isolated: Bool = uitest || unittest || selftest
    ) -> URL {
        if isolated {
            return URL(fileURLWithPath: NSTemporaryDirectory())
                .appendingPathComponent("greenlight-tryout-policy-\(ProcessInfo.processInfo.processIdentifier).json")
        }
        if let raw = env["GREENLIGHT_TRYOUT_POLICY"], !raw.isEmpty {
            return URL(fileURLWithPath: (raw as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".greenlight-tryout/host-policy.json")
    }

    static func sanitizedWorkerID(_ raw: String) -> String {
        let first = raw.lowercased().split(separator: ".").first.map(String.init) ?? ""
        let mapped = first.map { ch -> Character in
            (ch.isASCII && (ch.isLetter || ch.isNumber || ch == "." || ch == "_" || ch == "-")) ? ch : "-"
        }
        let trimmed = String(mapped).trimmingCharacters(in: CharacterSet(charactersIn: ".-_"))
        let clipped = String(trimmed.prefix(40))
        return clipped.isEmpty ? "mac-worker" : clipped
    }

    static func parseHHMM(_ raw: String?, fallback: (Int, Int)) -> (Int, Int) {
        guard let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines) else { return fallback }
        let parts = s.split(separator: ":")
        guard parts.count == 2, parts[0].count == 2, parts[1].count == 2,
              let h = Int(parts[0]), let m = Int(parts[1]),
              (0..<24).contains(h), (0..<60).contains(m) else { return fallback }
        return (h, m)
    }

    static func isInGuiWindow(
        hour: Int,
        minute: Int,
        startHHMM: String = guiStart,
        endHHMM: String = guiEnd
    ) -> Bool {
        let s = parseHHMM(startHHMM, fallback: (3, 0))
        let e = parseHHMM(endHHMM, fallback: (8, 30))
        let startM = s.0 * 60 + s.1
        let endM = e.0 * 60 + e.1
        let curM = hour * 60 + minute
        if startM == endM { return false }
        if startM < endM { return curM >= startM && curM < endM }
        return curM >= startM || curM < endM
    }

    static func isInGuiWindow(
        date: Date = Date(),
        calendar: Calendar = .current,
        startHHMM: String = guiStart,
        endHHMM: String = guiEnd
    ) -> Bool {
        let comps = calendar.dateComponents([.hour, .minute], from: date)
        return isInGuiWindow(hour: comps.hour ?? 0, minute: comps.minute ?? 0, startHHMM: startHHMM, endHHMM: endHHMM)
    }

    static func parseACPower(_ pmsetOut: String) -> Bool {
        if pmsetOut.contains("Battery Power") { return false }
        return pmsetOut.contains("AC Power")
    }

    static func statusSummary(
        enabled: Bool,
        remoteHost: String,
        acPower: Bool,
        screenLocked: Bool,
        inGuiWindow: Bool,
        running: Bool = true,
        errorText: String = "",
        guiStart: String = guiStart,
        guiEnd: String = guiEnd
    ) -> String {
        if !errorText.isEmpty && !enabled {
            return "Off (warning: \(errorText))."
        }
        if isLocalHost(remoteHost) {
            return "Connect Greenlight to a remote host above to use this Mac as a second test host."
        }
        if !enabled {
            return "Off. Test jobs stay on the other host."
        }
        if !errorText.isEmpty && !running {
            return "Worker offline · \(errorText)"
        }
        if !running {
            return "Starting worker…"
        }
        if !acPower {
            return "On battery · Paused until plugged in."
        }
        if inGuiWindow {
            return screenLocked
                ? "Plugged in · Screen locked: windowless jobs only (app UI tests go to the other host)."
                : "Plugged in · Taking all jobs until \(guiEnd) (app UI tests stop at \(guiEnd))."
        }
        return "Plugged in · Taking windowless jobs now; app UI tests run \(guiStart)–\(guiEnd) while unlocked."
    }

    static func readPolicy(from url: URL = defaultPolicyURL()) -> (enabled: Bool?, guiStart: String, guiEnd: String) {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return (nil, guiStart, guiEnd)
        }
        var enabled: Bool? = nil
        if let num = obj["enabled"] as? NSNumber, CFGetTypeID(num) == CFBooleanGetTypeID() {
            enabled = num.boolValue
        }
        let s = parseHHMM(obj["gui_start"] as? String, fallback: (3, 0))
        let e = parseHHMM(obj["gui_end"] as? String, fallback: (8, 30))
        return (enabled, String(format: "%02d:%02d", s.0, s.1), String(format: "%02d:%02d", e.0, e.1))
    }

    static func readPolicyEnabled(from url: URL = defaultPolicyURL()) -> Bool? {
        readPolicy(from: url).enabled
    }

    @discardableResult
    static func writePolicy(
        enabled: Bool,
        to url: URL = defaultPolicyURL(),
        guiStart overrideStart: String? = nil,
        guiEnd overrideEnd: String? = nil
    ) -> Bool {
        let fm = FileManager.default
        let dir = url.deletingLastPathComponent()
        do {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let lockPath = dir.appendingPathComponent(".\(url.lastPathComponent).lock").path
            let fd = open(lockPath, O_CREAT | O_RDWR, 0o600)
            if fd >= 0 { _ = flock(fd, LOCK_EX) }
            defer {
                if fd >= 0 {
                    _ = flock(fd, LOCK_UN)
                    close(fd)
                }
            }
            let existing = readPolicy(from: url)
            let s = parseHHMM(overrideStart ?? existing.guiStart, fallback: (3, 0))
            let e = parseHHMM(overrideEnd ?? existing.guiEnd, fallback: (8, 30))
            let obj: [String: Any] = [
                "enabled": enabled,
                "gui_start": String(format: "%02d:%02d", s.0, s.1),
                "gui_end": String(format: "%02d:%02d", e.0, e.1),
                "updated_at": Int(Date().timeIntervalSince1970),
            ]
            let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
            try data.write(to: url, options: .atomic)
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            return true
        } catch {
            return false
        }
    }

    static func workerShellCommand(
        server: String,
        workerId: String,
        remoteHome: String,
        remoteCode: String,
        policyPath: String,
        localCode: String,
        prefix: String
    ) -> String {
        let pathExport = "PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH\"; export PATH; "
        let script = "\(shellPath(localCode))/scripts/tryout_worker.py"
        return "\(pathExport)\(prefix)\(pythonPath(on: "local"))exec python3 \(script) run "
            + "--server \(shellQuote(server)) --id \(shellQuote(workerId)) "
            + "--remote-home \(shellQuote(remoteHome)) --remote-code \(shellQuote(remoteCode)) "
            + "--policy \(shellQuote(policyPath))"
    }

    func copyWakeCommand() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(Self.wakeApplyCommand, forType: .string)
        copiedWakeCommand = true
        copiedResetWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.copiedWakeCommand = false }
        copiedResetWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0, execute: work)
    }

    func refreshSensors() {
        guard !uitest && !unittest && !selftest else { return }
        let policyURL = Self.defaultPolicyURL()
        sensorQ.async { [weak self] in
            let p = Subprocess.runBounded(exe: "/usr/bin/pmset", args: ["-g", "batt"], timeout: 5)
            let ac = p.exitCode == 0 && Self.parseACPower(p.stdout)
            let dict = CGSessionCopyCurrentDictionary() as? [String: Any]
            let locked = (dict?["CGSSessionScreenIsLocked"] as? Bool) ?? false
            let pol = Self.readPolicy(from: policyURL)
            DispatchQueue.main.async {
                guard let self else { return }
                self.acPower = ac
                self.screenLocked = locked
                self.guiStartText = pol.guiStart
                self.guiEndText = pol.guiEnd
            }
        }
    }

    /// Syncs the policy file and starts or stops the outbound pull-worker subprocess.
    func sync(enabled: Bool, server: String = host, workerLabel: String = AppSettings.shared.localShown) {
        let policyURL = Self.defaultPolicyURL()
        let wrote = Self.writePolicy(enabled: enabled, to: policyURL)
        policyWriteError = wrote ? "" : "Could not save host-policy.json"
        let pol = Self.readPolicy(from: policyURL)
        guiStartText = pol.guiStart
        guiEndText = pol.guiEnd
        refreshSensors()
        guard !uitest && !unittest && !selftest else {
            wantRunning = false
            running = false
            return
        }
        if !enabled || isLocalHost(server) {
            stop()
            return
        }
        wantRunning = true
        if currentServer != server {
            terminateProc(wait: false)
            currentServer = server
        }
        if proc?.isRunning == true { return }
        backoffSecs = 2
        lastError = ""
        launchWorker(server: server, workerId: Self.sanitizedWorkerID(workerLabel), policyPath: policyURL.path)
    }

    func woke() {
        refreshSensors()
        if let p = proc, p.isRunning {
            kill(p.processIdentifier, SIGUSR1)
        } else if wantRunning && !currentServer.isEmpty {
            restartWork?.cancel()
            restartWork = nil
            launchWorker(
                server: currentServer,
                workerId: Self.sanitizedWorkerID(AppSettings.shared.localShown),
                policyPath: Self.defaultPolicyURL().path
            )
        }
    }

    func stop() {
        wantRunning = false
        restartWork?.cancel()
        restartWork = nil
        terminateProc(wait: true)
        running = false
    }

    private func terminateProc(wait: Bool) {
        killFallbackWork?.cancel()
        killFallbackWork = nil
        errPipe?.fileHandleForReading.readabilityHandler = nil
        errPipe = nil
        guard let p = proc else { return }
        proc = nil
        guard p.isRunning else { return }
        let pid = p.processIdentifier
        p.terminate()
        if wait {
            let deadline = Date().addingTimeInterval(1.5)
            while p.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if p.isRunning {
                kill(pid, SIGKILL)
                let killDeadline = Date().addingTimeInterval(0.5)
                while p.isRunning && Date() < killDeadline {
                    Thread.sleep(forTimeInterval: 0.05)
                }
            }
        } else {
            let work = DispatchWorkItem {
                if p.isRunning { kill(pid, SIGKILL) }
            }
            killFallbackWork = work
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 5.0, execute: work)
        }
    }

    private func scheduleRestart() {
        guard wantRunning else { return }
        restartWork?.cancel()
        let delay = backoffSecs
        backoffSecs = min(backoffSecs * 2, 60)
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.wantRunning else { return }
            self.launchWorker(
                server: self.currentServer,
                workerId: Self.sanitizedWorkerID(AppSettings.shared.localShown),
                policyPath: Self.defaultPolicyURL().path
            )
        }
        restartWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    private func launchWorker(server: String, workerId: String, policyPath: String) {
        guard wantRunning && !isLocalHost(server) else { return }
        let localCode = hostPaths(for: "local", defaultHost: server, home: greenlightHome, code: greenlightCode).code
        let prefix = localBackendPrefix(server: server, serverCode: greenlightCode)
        let cmd = Self.workerShellCommand(
            server: server,
            workerId: workerId,
            remoteHome: greenlightHome,
            remoteCode: greenlightCode,
            policyPath: policyPath,
            localCode: localCode,
            prefix: prefix
        )
        let p = Process()
        let pipe = Pipe()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", cmd]
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        p.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] fh in
            let data = fh.availableData
            if data.isEmpty {
                fh.readabilityHandler = nil
                return
            }
            if let text = String(data: data, encoding: .utf8) {
                let line = text.split(whereSeparator: \.isNewline).last.map(String.init)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if !line.isEmpty {
                    let clipped = String(line.prefix(120))
                    DispatchQueue.main.async { [weak self] in
                        self?.lastError = clipped
                    }
                }
            }
        }
        p.terminationHandler = { [weak self] exited in
            DispatchQueue.main.async {
                pipe.fileHandleForReading.readabilityHandler = nil
                guard let self, self.proc === exited else { return }
                if let started = self.startedAt, Date().timeIntervalSince(started) >= 60 {
                    self.backoffSecs = 2
                }
                self.proc = nil
                self.errPipe = nil
                self.running = false
                if exited.terminationStatus != 0 && self.lastError.isEmpty {
                    self.lastError = "exit \(exited.terminationStatus)"
                }
                self.scheduleRestart()
            }
        }
        do {
            try p.run()
            proc = p
            errPipe = pipe
            startedAt = Date()
            running = true
            lastError = ""
        } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            proc = nil
            errPipe = nil
            running = false
            lastError = error.localizedDescription
            scheduleRestart()
        }
    }
}
