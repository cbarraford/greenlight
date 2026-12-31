import Foundation

/// Offline Swift unit tests for `TestHostWorker` (Mac second test host switch, policy isolation, power/window rules, wake command, signal delivery).
func runTestHostWorkerUnitTests(check: (String, Bool) -> Void) {
    // 1. Worker ID sanitization matches Python WORKER_ID_RE
    check("test host: worker ID strips domain and unsafe characters",
          TestHostWorker.sanitizedWorkerID("My-MacBook.local") == "my-macbook"
          && TestHostWorker.sanitizedWorkerID("Alice's Mac!") == "alice-s-mac"
          && TestHostWorker.sanitizedWorkerID("...") == "mac-worker")

    // 2. Overnight GUI window [03:00, 08:30) local time boundaries & custom windows
    check("test host: GUI window enforces 03:00-08:30 and custom windows",
          !TestHostWorker.isInGuiWindow(hour: 2, minute: 59)
          && TestHostWorker.isInGuiWindow(hour: 3, minute: 0)
          && TestHostWorker.isInGuiWindow(hour: 8, minute: 29)
          && !TestHostWorker.isInGuiWindow(hour: 8, minute: 30)
          && !TestHostWorker.isInGuiWindow(hour: 14, minute: 0)
          && TestHostWorker.isInGuiWindow(hour: 23, minute: 30, startHHMM: "23:00", endHHMM: "06:00")
          && !TestHostWorker.isInGuiWindow(hour: 6, minute: 0, startHHMM: "23:00", endHHMM: "06:00"))

    // 3. AC power parser is fail-closed
    check("test host: AC power parser accepts AC Power and rejects battery or empty output",
          TestHostWorker.parseACPower("Now drawing from 'AC Power'\n -InternalBattery-0\t100%")
          && !TestHostWorker.parseACPower("Now drawing from 'Battery Power'\n -InternalBattery-0\t80%")
          && !TestHostWorker.parseACPower(""))

    // 4. Status summaries cover every state cleanly including disconnected worker and errors
    let localMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "local", acPower: true, screenLocked: false, inGuiWindow: false)
    let offMsg = TestHostWorker.statusSummary(enabled: false, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false)
    let battMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: false, screenLocked: false, inGuiWindow: false)
    let dayMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false)
    let nightLocked = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: true, inGuiWindow: true)
    let nightOpen = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: true)
    let startingMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false, running: false)
    let errMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false, running: false, errorText: "ssh failed")
    check("test host: status summary reflects host, switch, power, lock, window, and worker state",
          localMsg.contains("remote host")
          && offMsg.hasPrefix("Off.")
          && battMsg.contains("On battery")
          && dayMsg.contains("windowless") && dayMsg.contains("03:00–08:30")
          && nightLocked.contains("Screen locked")
          && nightOpen.contains("08:30")
          && startingMsg.contains("Starting worker")
          && errMsg.contains("Worker offline") && errMsg.contains("ssh failed"))

    // 5. Policy URL isolation wins over GREENLIGHT_TRYOUT_POLICY under test modes
    let sentinelDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("gl-testhost-sentinel-\(ProcessInfo.processInfo.processIdentifier)")
    try? FileManager.default.createDirectory(at: sentinelDir, withIntermediateDirectories: true)
    let sentinelFile = sentinelDir.appendingPathComponent("sentinel.json")
    try? "{\"sentinel\":true}\n".data(using: .utf8)?.write(to: sentinelFile)
    defer { try? FileManager.default.removeItem(at: sentinelDir) }

    let isoURL = TestHostWorker.defaultPolicyURL(env: ["GREENLIGHT_TRYOUT_POLICY": sentinelFile.path], isolated: true)
    let prodURL = TestHostWorker.defaultPolicyURL(env: [:], isolated: false)
    let envURL = TestHostWorker.defaultPolicyURL(env: ["GREENLIGHT_TRYOUT_POLICY": sentinelFile.path], isolated: false)
    check("test host: isolated policy path ignores env override and never touches sentinel file",
          isoURL.path != sentinelFile.path
          && !isoURL.path.contains(".greenlight-tryout")
          && prodURL.path.hasSuffix(".greenlight-tryout/host-policy.json")
          && envURL.path == sentinelFile.path
          && FileManager.default.fileExists(atPath: sentinelFile.path))

    // 6. Atomic policy write/read preserves CLI custom hours, rejects string booleans, and reports unwritable paths
    let tmpDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("gl-testhost-unit-\(ProcessInfo.processInfo.processIdentifier)")
    try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: tmpDir) }
    let tmpPolicy = tmpDir.appendingPathComponent("policy.json")

    let wCustom = TestHostWorker.writePolicy(enabled: true, to: tmpPolicy, guiStart: "02:30", guiEnd: "07:45")
    let wToggleOff = TestHostWorker.writePolicy(enabled: false, to: tmpPolicy)
    let preserved = TestHostWorker.readPolicy(from: tmpPolicy)

    let badBoolFile = tmpDir.appendingPathComponent("bad-bool.json")
    try? "{\"enabled\":\"false\"}\n".data(using: .utf8)?.write(to: badBoolFile)
    let badBoolRead = TestHostWorker.readPolicyEnabled(from: badBoolFile)

    let unwritableBlocker = tmpDir.appendingPathComponent("not-a-dir")
    try? "x".data(using: .utf8)?.write(to: unwritableBlocker)
    let writeFail = !TestHostWorker.writePolicy(enabled: true, to: unwritableBlocker.appendingPathComponent("policy.json"))

    check("test host: policy preserves custom hours, rejects non-boolean enabled, and surfaces write failure",
          wCustom && wToggleOff
          && preserved.enabled == false
          && preserved.guiStart == "02:30" && preserved.guiEnd == "07:45"
          && badBoolRead == nil
          && writeFail)

    // 7. AppSettings switch persists to ud and isolated policy without deleting pre-existing files
    let keepSwitch = AppSettings.shared.testHostEnabled
    let defaultIso = TestHostWorker.defaultPolicyURL()
    let existedBefore = FileManager.default.fileExists(atPath: defaultIso.path)
    defer {
        AppSettings.shared.testHostEnabled = keepSwitch
        if !existedBefore {
            try? FileManager.default.removeItem(at: defaultIso)
            try? FileManager.default.removeItem(at: defaultIso.deletingLastPathComponent().appendingPathComponent(".\(defaultIso.lastPathComponent).lock"))
        }
    }
    AppSettings.shared.testHostEnabled = true
    let savedOn = ud.bool(forKey: "testHostEnabled") && TestHostWorker.readPolicyEnabled() == true && !TestHostWorker.shared.running
    AppSettings.shared.testHostEnabled = false
    let savedOff = !ud.bool(forKey: "testHostEnabled") && TestHostWorker.readPolicyEnabled() == false
    check("test host: AppSettings switch persists to ud and isolated policy file without spawning worker in tests",
          savedOn && savedOff && FileManager.default.fileExists(atPath: sentinelFile.path))

    // 8. Worker command uses exec python3, quotes arguments safely, and delivers SIGUSR1 + SIGTERM directly to Python
    let stubDir = tmpDir.appendingPathComponent("stub-code")
    let scriptsDir = stubDir.appendingPathComponent("scripts")
    try? FileManager.default.createDirectory(at: scriptsDir, withIntermediateDirectories: true)
    let sigLog = tmpDir.appendingPathComponent("sig.log")
    let stubScript = scriptsDir.appendingPathComponent("tryout_worker.py")
    let stubBody = """
    import os, signal, sys, time
    log = \(String(reflecting: sigLog.path))
    def rec(msg):
        with open(log, "a") as fh:
            fh.write(f"{os.getpid()}:{msg}\\n")
            fh.flush()
    stop = False
    def on_usr1(_s, _f): rec("USR1")
    def on_term(_s, _f):
        global stop
        rec("TERM")
        stop = True
    signal.signal(signal.SIGUSR1, on_usr1)
    signal.signal(signal.SIGTERM, on_term)
    rec("READY")
    end = time.monotonic() + 10.0
    while not stop and time.monotonic() < end:
        time.sleep(0.05)
    """
    try? stubBody.data(using: .utf8)?.write(to: stubScript)

    let cmd = TestHostWorker.workerShellCommand(
        server: "buildbox",
        workerId: "my-mac",
        remoteHome: "~/.greenlight",
        remoteCode: "~/.claude/skills/greenlight",
        policyPath: "/tmp/my policy.json",
        localCode: stubDir.path,
        prefix: ""
    )
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/sh")
    p.arguments = ["-c", cmd]
    p.standardInput = FileHandle.nullDevice
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    var directSignalsOK = false
    if (try? p.run()) != nil {
        let readyDeadline = Date().addingTimeInterval(4.0)
        while Date() < readyDeadline {
            if let s = try? String(contentsOf: sigLog, encoding: .utf8), s.contains("READY") { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        let pid = p.processIdentifier
        kill(pid, SIGUSR1)
        let usr1Deadline = Date().addingTimeInterval(3.0)
        while Date() < usr1Deadline {
            if let s = try? String(contentsOf: sigLog, encoding: .utf8), s.contains("USR1") { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        let aliveAfterUsr1 = p.isRunning
        p.terminate()
        let termDeadline = Date().addingTimeInterval(3.0)
        while p.isRunning && Date() < termDeadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if p.isRunning { kill(pid, SIGKILL) }
        let logText = (try? String(contentsOf: sigLog, encoding: .utf8)) ?? ""
        directSignalsOK = aliveAfterUsr1 && !p.isRunning
            && logText.contains("\(pid):READY")
            && logText.contains("\(pid):USR1")
            && logText.contains("\(pid):TERM")
    }

    check("test host: worker shell command execs python3 directly so SIGUSR1 and SIGTERM reach Python",
          cmd.contains("exec python3")
          && cmd.contains("/opt/local/bin")
          && cmd.contains("/nix/var/nix/profiles/default/bin")
          && cmd.contains("$HOME/.nix-profile/bin")
          && cmd.contains("tryout_worker.py run")
          && cmd.contains("--server 'buildbox'")
          && cmd.contains("--policy '/tmp/my policy.json'")
          && TestHostWorker.wakeApplyCommand.contains("sudo pmset repeat wakeorpoweron")
          && TestHostWorker.wakeCancelCommand.contains("sudo pmset repeat cancel")
          && directSignalsOK)
}
