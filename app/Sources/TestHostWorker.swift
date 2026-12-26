import AppKit
import Combine
import Foundation

/// Supervises the outbound Mac pull-worker (`scripts/tryout_worker.py`) and manages `~/.greenlight-tryout/host-policy.json`.
/// Connects outbound over this Mac's existing SSH route to the Greenlight host so Remote Login never needs to be enabled.
final class TestHostWorker: ObservableObject {
    static let shared = TestHostWorker()

    static let guiStart = "03:00"
    static let guiEnd = "08:30"
    static let wakeApplyCommand = "sudo pmset repeat wakeorpoweron MTWRFSU 02:58:00"
    static let wakeCheckCommand = "pmset -g sched"
    static let wakeCancelCommand = "sudo pmset repeat cancel"

    @Published var acPower: Bool = true
    @Published var screenLocked: Bool = false
    @Published var running: Bool = false
    @Published var copiedWakeCommand: Bool = false
    @Published var showWakeCommands: Bool = false

    private var proc: Process?
    private var restartWork: DispatchWorkItem?
    private var backoffSecs: TimeInterval = 2
    private var wantRunning = false
    private var currentServer = ""
    private var copiedResetWork: DispatchWorkItem?
    private let sensorQ = DispatchQueue(label: "dev.greenlight.testhost.sensors", qos: .utility)

    init() {}

    /// Policy file path (`~/.greenlight-tryout/host-policy.json` in production; isolated tempdir under `--uitest`/`--unittest`).
    static func defaultPolicyURL(env: [String: String] = ProcessInfo.processInfo.environment, isolated: Bool = uitest || unittest) -> URL {
        if let raw = env["GREENLIGHT_TRYOUT_POLICY"], !raw.isEmpty {
            return URL(fileURLWithPath: (raw as NSString).expandingTildeInPath)
        }
        if isolated {
            return URL(fileURLWithPath: NSTemporaryDirectory())
                .appendingPathComponent("greenlight-tryout-policy-\(ProcessInfo.processInfo.processIdentifier).json")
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

    static func isInGuiWindow(hour: Int, minute: Int) -> Bool {
        let mins = hour * 60 + minute
        return mins >= 180 && mins < 510  // [03:00, 08:30) local time
    }

    static func isInGuiWindow(date: Date = Date(), calendar: Calendar = .current) -> Bool {
        let comps = calendar.dateComponents([.hour, .minute], from: date)
        return isInGuiWindow(hour: comps.hour ?? 0, minute: comps.minute ?? 0)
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
        inGuiWindow: Bool
    ) -> String {
        if isLocalHost(remoteHost) {
            return "Connect Greenlight to a remote host above to use this Mac as a second test host."
        }
        if !enabled {
            return "Off. Test jobs stay on the other host."
        }
        if !acPower {
            return "On battery · Paused until plugged in."
        }
        if inGuiWindow {
            return screenLocked
                ? "Plugged in · Screen locked: windowless jobs only (app UI tests go to the other host)."
                : "Plugged in · Taking all jobs until 08:30 (app UI tests stop at 08:30)."
        }
        return "Plugged in · Taking windowless jobs now; app UI tests run 03:00–08:30 while unlocked."
    }

    @discardableResult
    static func writePolicy(enabled: Bool, to url: URL = defaultPolicyURL()) -> Bool {
        let fm = FileManager.default
        let dir = url.deletingLastPathComponent()
        do {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let obj: [String: Any] = [
                "enabled": enabled,
                "gui_start": guiStart,
                "gui_end": guiEnd,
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

    static func readPolicyEnabled(from url: URL = defaultPolicyURL()) -> Bool? {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return obj["enabled"] as? Bool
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
        return "\(pathExport)\(prefix)\(pythonPath(on: "local"))python3 \(script) run "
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
        guard !uitest && !unittest else { return }
        sensorQ.async { [weak self] in
            let p = Subprocess.runBounded(exe: "/usr/bin/pmset", args: ["-g", "batt"], timeout: 5)
            let ac = p.exitCode == 0 && Self.parseACPower(p.stdout)
            let dict = CGSessionCopyCurrentDictionary() as? [String: Any]
            let locked = (dict?["CGSSessionScreenIsLocked"] as? Bool) ?? false
            DispatchQueue.main.async {
                guard let self else { return }
                self.acPower = ac
                self.screenLocked = locked
            }
        }
    }

    /// Syncs the policy file and starts or stops the outbound pull-worker subprocess.
    func sync(enabled: Bool, server: String = host, workerLabel: String = AppSettings.shared.localShown) {
        let policyURL = Self.defaultPolicyURL()
        _ = Self.writePolicy(enabled: enabled, to: policyURL)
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
            terminateProc()
            currentServer = server
        }
        if proc?.isRunning == true { return }
        backoffSecs = 2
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
        terminateProc()
        running = false
    }

    private func terminateProc() {
        if let p = proc, p.isRunning {
            p.terminate()
        }
        proc = nil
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
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", cmd]
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        p.terminationHandler = { [weak self] exited in
            DispatchQueue.main.async {
                guard let self, self.proc === exited else { return }
                self.proc = nil
                self.running = false
                guard self.wantRunning else { return }
                let delay = self.backoffSecs
                self.backoffSecs = min(self.backoffSecs * 2, 60)
                let work = DispatchWorkItem { [weak self] in
                    guard let self, self.wantRunning else { return }
                    self.launchWorker(
                        server: self.currentServer,
                        workerId: Self.sanitizedWorkerID(AppSettings.shared.localShown),
                        policyPath: Self.defaultPolicyURL().path
                    )
                }
                self.restartWork = work
                DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
            }
        }
        do {
            try p.run()
            proc = p
            running = true
        } catch {
            proc = nil
            running = false
        }
    }
}
