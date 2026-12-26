import Foundation

/// Offline Swift unit tests for `TestHostWorker` (Mac second test host switch, policy isolation, power/window rules, wake command).
func runTestHostWorkerUnitTests(check: (String, Bool) -> Void) {
    // 1. Worker ID sanitization matches Python WORKER_ID_RE
    check("test host: worker ID strips domain and unsafe characters",
          TestHostWorker.sanitizedWorkerID("My-MacBook.local") == "my-macbook"
          && TestHostWorker.sanitizedWorkerID("Alice's Mac!") == "alice-s-mac"
          && TestHostWorker.sanitizedWorkerID("...") == "mac-worker")

    // 2. Overnight GUI window [03:00, 08:30) local time boundaries
    check("test host: GUI window is strictly 03:00 to 08:30 local time",
          !TestHostWorker.isInGuiWindow(hour: 2, minute: 59)
          && TestHostWorker.isInGuiWindow(hour: 3, minute: 0)
          && TestHostWorker.isInGuiWindow(hour: 8, minute: 29)
          && !TestHostWorker.isInGuiWindow(hour: 8, minute: 30)
          && !TestHostWorker.isInGuiWindow(hour: 14, minute: 0))

    // 3. AC power parser is fail-closed
    check("test host: AC power parser accepts AC Power and rejects battery or empty output",
          TestHostWorker.parseACPower("Now drawing from 'AC Power'\n -InternalBattery-0\t100%")
          && !TestHostWorker.parseACPower("Now drawing from 'Battery Power'\n -InternalBattery-0\t80%")
          && !TestHostWorker.parseACPower(""))

    // 4. Status summaries cover every state cleanly
    let localMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "local", acPower: true, screenLocked: false, inGuiWindow: false)
    let offMsg = TestHostWorker.statusSummary(enabled: false, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false)
    let battMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: false, screenLocked: false, inGuiWindow: false)
    let dayMsg = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: false)
    let nightLocked = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: true, inGuiWindow: true)
    let nightOpen = TestHostWorker.statusSummary(enabled: true, remoteHost: "server", acPower: true, screenLocked: false, inGuiWindow: true)
    check("test host: status summary reflects host, switch, power, lock, and window",
          localMsg.contains("remote host")
          && offMsg.hasPrefix("Off.")
          && battMsg.contains("On battery")
          && dayMsg.contains("windowless") && dayMsg.contains("03:00–08:30")
          && nightLocked.contains("Screen locked")
          && nightOpen.contains("08:30"))

    // 5. Policy URL isolation under --unittest/--uitest (never touches real ~/.greenlight-tryout)
    let isoURL = TestHostWorker.defaultPolicyURL(env: [:], isolated: true)
    let prodURL = TestHostWorker.defaultPolicyURL(env: [:], isolated: false)
    let envURL = TestHostWorker.defaultPolicyURL(env: ["GREENLIGHT_TRYOUT_POLICY": "/tmp/custom-policy.json"], isolated: false)
    check("test host: policy path stays isolated under tests and honors env override",
          !isoURL.path.contains(".greenlight-tryout")
          && prodURL.path.hasSuffix(".greenlight-tryout/host-policy.json")
          && envURL.path == "/tmp/custom-policy.json")

    // 6. Atomic policy write/read + AppSettings switch wiring
    let tmpPolicy = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("gl-testhost-unit-\(ProcessInfo.processInfo.processIdentifier).json")
    defer { try? FileManager.default.removeItem(at: tmpPolicy) }
    let w1 = TestHostWorker.writePolicy(enabled: true, to: tmpPolicy)
    let r1 = TestHostWorker.readPolicyEnabled(from: tmpPolicy)
    let w2 = TestHostWorker.writePolicy(enabled: false, to: tmpPolicy)
    let r2 = TestHostWorker.readPolicyEnabled(from: tmpPolicy)
    check("test host: policy file writes and reads enabled flag atomically",
          w1 && r1 == true && w2 && r2 == false)

    let keepSwitch = AppSettings.shared.testHostEnabled
    defer {
        AppSettings.shared.testHostEnabled = keepSwitch
        try? FileManager.default.removeItem(at: TestHostWorker.defaultPolicyURL())
    }
    AppSettings.shared.testHostEnabled = true
    let savedOn = ud.bool(forKey: "testHostEnabled") && TestHostWorker.readPolicyEnabled() == true && !TestHostWorker.shared.running
    AppSettings.shared.testHostEnabled = false
    let savedOff = !ud.bool(forKey: "testHostEnabled") && TestHostWorker.readPolicyEnabled() == false
    check("test host: AppSettings switch persists to ud and isolated policy file without spawning worker in tests",
          savedOn && savedOff)

    // 7. Worker command quoting & wake schedule strings
    let cmd = TestHostWorker.workerShellCommand(
        server: "buildbox",
        workerId: "my-mac",
        remoteHome: "~/.greenlight",
        remoteCode: "~/.claude/skills/greenlight",
        policyPath: "/tmp/my policy.json",
        localCode: "~/.claude/skills/greenlight",
        prefix: ""
    )
    check("test host: worker shell command quotes arguments safely and exposes wake schedule commands",
          cmd.contains("tryout_worker.py run")
          && cmd.contains("--server 'buildbox'")
          && cmd.contains("--policy '/tmp/my policy.json'")
          && TestHostWorker.wakeApplyCommand.contains("sudo pmset repeat wakeorpoweron")
          && TestHostWorker.wakeCancelCommand.contains("sudo pmset repeat cancel"))
}
