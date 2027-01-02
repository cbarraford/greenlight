import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit
import UserNotifications

// MARK: core, config, inbox, and keychain unit tests

/// Runs the main run loop until `done()` holds or `secs` pass: a fixed short spin flakes on a loaded runner, where the
/// main-queue blocks it waits for haven't run yet. True when `done()` held.
@discardableResult
func spin(until done: () -> Bool, secs: Double = 5) -> Bool {
    let deadline = Date() + secs
    while !done() && Date() < deadline { RunLoop.main.run(until: Date() + 0.01) }
    return done()
}

/// Deterministic Core.swift state-machine tests using `sshOverride` (zero real subprocesses).
func runCoreUnitTests(check: (String, Bool) -> Void) {
    defer { sshOverride = nil }
    var sshLog = [(remote: String, host: String, stdin: String)]()
    var responder: (String, String, String) -> (lines: [String], code: Int32) = { _, _, _ in ([], 0) }
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }

    // 1. Shared AppSettings & TelemetryStore across Core sessions (no follow() mirror sinks) + restyle + acted + fed + model switching
    let mainC = Core(session: -9010), childC = Core(session: -9011)
    defer {
        try? FileManager.default.removeItem(at: mainC.transcriptFile)
        try? FileManager.default.removeItem(at: mainC.questionsURL)
        try? FileManager.default.removeItem(at: childC.transcriptFile)
        try? FileManager.default.removeItem(at: childC.questionsURL)
    }
    mainC.effort = "high"
    childC.name = "Buddy"
    let syncedEffort = childC.effort == "high", syncedName = mainC.name == "Buddy"
    let look0 = mainC.look
    mainC.restyle { fontSize = 14 }
    let syncedLook = childC.look == look0 + 1 && childC.chromeLook.look == look0 + 1 && mainC.chromeLook.name == "Buddy"
    let savedBudgetBefore = mainC.bannerBudget
    childC.bannerBudget = 7
    let syncedBudget = mainC.bannerBudget == 7
    mainC.bannerBudget = savedBudgetBefore
    mainC.settingsOpen = true
    let syncedSettingsOpen = childC.settingsOpen
    childC.settingsOpen = false
    mainC.updateHostMetrics(["local": ["cpu": ["pct": 42.0], "mem": ["pct": 55.0]]], defaultHost: "local")
    let syncedMetrics = childC.hostMetrics["local"]?.cpu?.pct == 42.0
    mainC.show(DwimToast(text: "Session-local toast"), for: nil)
    let isolatedToasts = !mainC.toasts.isEmpty && childC.toasts.isEmpty
    mainC.toasts = []
    check("core: two Core sessions share AppSettings and TelemetryStore directly without follow(), while keeping DwimStore toasts per-session",
          mainC.settings === childC.settings && mainC.telemetry === childC.telemetry && mainC.dwimStore !== childC.dwimStore
          && syncedEffort && syncedName && syncedLook && syncedBudget && syncedSettingsOpen && !mainC.settingsOpen && syncedMetrics && isolatedToasts)
    mainC.verbose = true
    mainC.acted("ws1", "merge", 0, "{}")
    mainC.acted("ws1", "merge", 1, #"{"error":"conflict"}"#)
    mainC.acted("ws1", "start an agent", 0, #"{"ok":false,"waiting":"trust","status":"sent, waiting on a trust prompt"}"#)
    // #175: each button that did something waits for Chief's next turn; a rescan, a confirm or a preflight question doesn't
    mainC.acted("Greenlight", "rescan", 0, "", tell: false)
    mainC.acted("ws1", "delete the workspace", 0, #"{"risks":["it's pinned"]}"#)
    mainC.acted("ws1", "start a task", 0, #"{"paused":true}"#)
    check("core: acted queues what each button did for Chief, not a rescan, a confirm or a preflight question",
          mainC.doneSince == ["- merge on ws1: done", "- merge on ws1: failed: conflict", "- start an agent on ws1: sent, waiting on a trust prompt"])
    check("core: actedLine names the MR and head (dash.py's, else the board row's) and cuts a long error short",
          actedLine("ws1", "merge", nil, ["ref": "#153", "sha": "0123456789abcdef"]) == "- merge on ws1 (#153, head 0123456789ab): done"
          && actedLine("ws1", "merge", "drift", ["error": "drift"], ["ref": "#9", "sha": "feedbeef"]) == "- merge on ws1 (#9, head feedbeef): failed: drift"
          && actedLine("ws2", "mark ready", "exit 1", nil) == "- mark ready on ws2: failed: exit 1"
          && actedLine("w", "merge", String(repeating: "x\n", count: 400), nil) == "- merge on w: failed: " + String(repeating: "x ", count: 150)
          && actedLine("w", "merge", nil, ["ref": "", "sha": ""]) == "- merge on w: done"
          && actedLine("n", "new workspace", nil, ["ok": true, "warn": "Setup failed (x); no agent started"]) == "- new workspace on n: done, but: Setup failed (x); no agent started"
          && mainC.made(#"{"ok":true,"name":"fix-it"}"#) == nil && mainC.made(#"{"ok":true,"path":"/srv/w/new"}"#) == "/srv/w/new"  // tree new answers a path, never a name
          && mainC.made(#"{"error":"no"}"#) == nil
          && sidebarOps.filter { actedVerb[$0] == nil } == ["info", "diff", "preview"])  // a new sidebar op that changes board state needs a verb
    for i in 0..<20 { mainC.acted("ws\(i)", "park", 0, "{}") }
    let capped = mainC.doneSince
    var sent: [String] = []
    responder = { r, _, _ in
        if r.contains("chat.py send") { sent.append(r); return ([#"{"e":"done","ok":\#(sent.count > 1),"text":"ok"}"#], 0) }
        return ([], 0)
    }
    mainC.send("hi")  // fails: the buttons come back for the next turn
    let kept = mainC.doneSince
    mainC.send("hi again")
    check("core: a chat turn takes the buttons as --done, once, out of the message; a failed turn gives them back",
          capped.count == Core.doneCap && capped.first == Core.doneMore && capped.last == "- park on ws19: done"
          && sent.count == 2 && sent.allSatisfy { $0.contains(" --done ") && $0.contains("park on ws19") } && kept == capped
          && mainC.doneSince.isEmpty && !mainC.msgs.contains { $0.text.contains("--done") || $0.text.contains("park on ws19") })
    // #986: oversized --done lines (such as a huge denied approval command) are newline-collapsed and capped in bytes
    let hugeLine = "Denied: " + String(repeating: "a\nb", count: 100_000)
    let boundedOne = Core.boundDone([hugeLine])
    let twelveLarge = (0..<12).map { i in "Denied \(i): " + String(repeating: "z", count: 900) }
    let boundedMany = Core.boundDone(twelveLarge)
    let boundedManyBytes = boundedMany.joined(separator: "\n").utf8.count
    let hugeMsg = Msg(.greenlight, "needs approval")
    hugeMsg.approvals = [Approval(id: "0123456789ab", tool: "Bash", what: String(repeating: "x\n", count: 50_000))]
    mainC.deny(hugeMsg)
    let hugeDeniedLine = mainC.doneSince.last ?? ""
    // A card's calls share the line: a long first command must not hide that the second was denied too
    let pairMsg = Msg(.greenlight, "needs approval")
    pairMsg.approvals = [Approval(id: "0123456789ac", tool: "Bash", what: "cat <<EOF\n" + String(repeating: "é\n", count: 5_000)),
                         Approval(id: "0123456789ad", tool: "Bash", what: "git push origin main")]
    mainC.deny(pairMsg)
    let pairLine = mainC.doneSince.last ?? ""
    let manyLine = Core.deniedLine((0..<40).map { "call\($0) " + String(repeating: "y", count: 200) })
    let crowd = Core.deniedLine((0..<300).map { "echo \($0)" })  // too many to name them all: the rest are counted, never dropped unsaid
    check("core: a denied card names every call, however long the first is (#986)",
          pairLine.hasPrefix("Denied: cat <<EOF é") && pairLine.hasSuffix("…, git push origin main") && pairLine.utf8.count <= Core.doneLineMaxBytes
          && (0..<40).allSatisfy { manyLine.contains("call\($0) ") } && manyLine.utf8.count <= Core.doneLineMaxBytes
          && crowd.hasPrefix("Denied: echo 0, echo 1, ") && crowd.hasSuffix(", echo 54, and 245 more") && crowd.utf8.count <= Core.doneLineMaxBytes
          && Core.deniedLine(["orca host list", "ls"]) == "Denied: orca host list, ls")
    mainC.doneSince = [hugeLine]
    mainC.send("after huge done")
    let hugeSent = sent.last ?? ""
    check("core: --done bounds each line and total byte size even for oversized denied commands (#986)",
          boundedOne.count == 1 && boundedOne[0].utf8.count <= Core.doneLineMaxBytes && boundedOne[0].hasSuffix("…") && !boundedOne[0].contains("\n")
          && boundedMany.first == Core.doneMore && boundedMany.last?.hasPrefix("Denied 11: ") == true && boundedManyBytes <= Core.doneMaxBytes
          && hugeDeniedLine.hasPrefix("Denied: ") && hugeDeniedLine.utf8.count <= Core.doneLineMaxBytes && !hugeDeniedLine.contains("\n")
          && hugeSent.contains(" --done ") && hugeSent.utf8.count < Core.doneMaxBytes + 2048 && mainC.doneSince.isEmpty)
    mainC.fed([["name": "w1", "state": "working", "step": "ci", "owner": "agent"]])
    mainC.fed([["name": "w1", "state": "needs", "step": "review", "owner": "me"]])
    mainC.model = "codex"
    let switchedNote = mainC.msgs.last?.text.contains("recent exchanges from this chat") == true
    mainC.model = "claude-opus-5-5"
    check("core: follow syncs settings bidirectionally, restyle bumps look, acted/fed log, model switch resets meter",
          syncedEffort && syncedName && mainC.look == look0 + 1 && switchedNote && mainC.context == 0
          && mainC.feed.lines.contains { $0.kind == .failed && $0.text.contains("conflict") })

    // 2. testHost, relaunch, loadGreenlightEvery, setGreenlightEvery
    mainC.runHost = "box"
    responder = { _, _, _ in (["ok"], 0) }; mainC.testHost(); let hOk = mainC.hostCheck
    responder = { _, _, _ in (["nopy"], 3) }; mainC.testHost(); let hNoPy = mainC.hostCheck
    responder = { _, _, _ in (["oldpy"], 3) }; mainC.testHost(); let hOldPy = mainC.hostCheck
    responder = { _, _, _ in ([], 255) }; mainC.testHost(); let h255 = mainC.hostCheck
    responder = { _, _, _ in ([], 1) }; mainC.testHost(); let hMiss = mainC.hostCheck
    check("core: testHost formats ok/nopy/ssh/missing states",
          hOk.contains("ready") && hNoPy.contains("no python3") && h255.contains("without asking anything") && hMiss.contains("Clone"))
    check("core: testHost names a python3 that's too old", hOldPy.contains("older than 3.12"))
    // Exercise testHost's actual remote shell probe (nopy, oldpy, missing script, ok) through /bin/sh
    do {
        let probeRoot = FileManager.default.temporaryDirectory.appendingPathComponent("gl-testhost-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: probeRoot) }
        let emptyBin = probeRoot.appendingPathComponent("empty-bin")
        let oldBin = probeRoot.appendingPathComponent("old-bin")
        let newBin = probeRoot.appendingPathComponent("new-bin")
        let codeDir = probeRoot.appendingPathComponent("code")
        try FileManager.default.createDirectory(at: emptyBin, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: oldBin, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: newBin, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: codeDir, withIntermediateDirectories: true)
        let whichPy: () -> String = {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/sh")
            p.arguments = ["-c", "command -v python3"]
            let out = Pipe()
            p.standardOutput = out
            p.standardError = FileHandle.nullDevice
            try? p.run()
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            let found = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return found.isEmpty ? "/usr/bin/python3" : found
        }
        let realPy = ProcessInfo.processInfo.environment["GREENLIGHT_TEST_PY"] ?? whichPy()
        let makePyStub: (URL, String) throws -> Void = { dir, verTuple in
            let dst = dir.appendingPathComponent("python3")
            let body = "#!/bin/sh\nexec \(shellQuote(realPy)) -c 'import sys; sys.version_info = \(verTuple); exec(sys.argv[1])' \"$2\"\n"
            try body.write(to: dst, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: dst.path)
        }
        try makePyStub(oldBin, "(3, 9, 6)")
        try makePyStub(newBin, "(3, 12, 0)")
        let savedCode = mainC.runCode
        defer { mainC.runCode = savedCode }
        mainC.runCode = codeDir.path
        let runProbe: (URL) -> (String, Int32) = { binDir in
            var captured = ""
            responder = { remote, _, _ in captured = remote; return ([], 0) }
            mainC.settings.testHost(executor: mainC.executor, dirs: ["~/.local/bin"])  // under probeRoot: this Mac's own Homebrew stays out
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/sh")
            p.arguments = ["-c", captured]
            p.environment = ["PATH": binDir.path, "HOME": probeRoot.path]
            let out = Pipe()
            p.standardOutput = out
            p.standardError = FileHandle.nullDevice
            try? p.run()
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            return (String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "", p.terminationStatus)
        }
        let rNoPy = runProbe(emptyBin)
        let rOldPy = runProbe(oldBin)
        let rMiss = runProbe(newBin)
        try FileManager.default.createDirectory(at: codeDir.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try "".write(to: codeDir.appendingPathComponent("scripts/greenlight.py"), atomically: true, encoding: .utf8)
        let rOk = runProbe(newBin)
        check("core: testHost shell probe detects missing/old/new python3 and greenlight.py",
              rNoPy == ("nopy", 3) && rOldPy == ("oldpy", 3) && rMiss.0.isEmpty && rMiss.1 != 0 && rOk == ("ok", 0))
        let homeBin = probeRoot.appendingPathComponent(".local/bin")
        try FileManager.default.createDirectory(at: homeBin, withIntermediateDirectories: true)
        try makePyStub(homeBin, "(3, 12, 0)")
        check("core: testHost finds a newer python3 off PATH", [emptyBin, oldBin].allSatisfy { runProbe($0) == ("pydir \(homeBin.path)\nok", 0) } && runProbe(newBin) == ("ok", 0))
    } catch {
        check("core: testHost shell probe setup", false)
    }

    // Relaunch opens the app (-n) only once the old one has quit, and gives up without opening if it hits the poll cap
    do {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("gl-relaunch-\(UUID().uuidString)")
        let fm = FileManager.default
        defer { try? fm.removeItem(at: dir) }
        try fm.createDirectory(at: dir, withIntermediateDirectories: true)
        let openStub = dir.appendingPathComponent("open")
        try Data("#!/bin/sh\nkill -0 \"$OLD\" 2>/dev/null && echo early || printf '%s\\n' \"$@\"\n".utf8).write(to: openStub)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: openStub.path)

        let old = Process(); old.executableURL = URL(fileURLWithPath: "/bin/sleep"); old.arguments = ["1.5"]
        try old.run()
        defer { if old.isRunning { old.terminate() }; old.waitUntilExit() }
        let t0 = Date(), again = Process(), out = Pipe(), pid = old.processIdentifier
        again.executableURL = URL(fileURLWithPath: "/bin/sh"); again.standardOutput = out
        again.arguments = AppSettings.relaunchArgs(pid: pid, app: "/tmp/My App.app")
        again.environment = ["PATH": dir.path + ":/bin:/usr/bin", "OLD": "\(pid)"]
        try again.run()
        old.waitUntilExit()
        let waitedOut = String(decoding: out.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        again.waitUntilExit()
        check("core: relaunch opens the app (-n) only after the old one has quit",
              waitedOut == "-n\n/tmp/My App.app\n" && Date().timeIntervalSince(t0) < 10.0)

        let stuck = Process(); stuck.executableURL = URL(fileURLWithPath: "/bin/sleep"); stuck.arguments = ["30"]
        try stuck.run()
        defer { if stuck.isRunning { stuck.terminate() }; stuck.waitUntilExit() }
        let t1 = Date(), capped = Process(), capOut = Pipe(), stuckPid = stuck.processIdentifier
        capped.executableURL = URL(fileURLWithPath: "/bin/sh"); capped.standardOutput = capOut
        capped.arguments = AppSettings.relaunchArgs(pid: stuckPid, app: "/tmp/My App.app", maxPolls: 3)
        capped.environment = ["PATH": dir.path + ":/bin:/usr/bin", "OLD": "\(stuckPid)"]
        try capped.run()
        let cappedOut = String(decoding: capOut.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        capped.waitUntilExit()
        check("core: relaunch stops waiting at the poll cap without opening a still-running app",
              cappedOut.isEmpty && capped.terminationStatus == 0 && Date().timeIntervalSince(t1) < 5.0)
    } catch {
        check("core: relaunch test setup", false)
    }

    // The first launch's offer to import: never switches an already-open Settings pane, asks again on the next launch, and stops once offered or unneeded
    let offerWas = ud.object(forKey: "importOffered"), paneWas = (mainC.settingsOpen, mainC.settingsTab, mainC.inboxOpen)
    do {
        defer { ud.set(offerWas, forKey: "importOffered"); (mainC.settingsOpen, mainC.settingsTab, mainC.inboxOpen) = paneWas }
        ud.removeObject(forKey: "importOffered")
        var importProbes = 0
        // Launch 1: Settings › Updates opens while import-detect is answering -> pane stays on Updates, offer stays pending for next launch
        mainC.settingsOpen = false; mainC.settingsTab = "General"
        let launch1 = App()
        responder = { r, _, _ in
            guard r.contains("import-detect") else { return ([], 0) }
            importProbes += 1
            launch1.greenlight.settingsTab = "Updates"; launch1.appSettings()
            return ([#"{"native":true,"repos":0,"sources":{"orca":true}}"#], 0)
        }
        launch1.offerImport()
        let firstKept = spin(until: { launch1.importProbe == nil })
            && importProbes == 1 && launch1.greenlight.settingsOpen && launch1.greenlight.settingsTab == "Updates"
            && !ud.bool(forKey: "importOffered")
        // Launch 2 (next launch, importOffered untouched): Settings is closed -> opens Settings › Import and marks offered
        mainC.settingsOpen = false; mainC.settingsTab = "General"
        let launch2 = App()
        responder = { r, _, _ in
            guard r.contains("import-detect") else { return ([], 0) }
            importProbes += 1
            return ([#"{"native":true,"repos":0,"sources":{"orca":true}}"#], 0)
        }
        launch2.offerImport()
        let nextOffered = spin(until: { launch2.importProbe == nil })
            && importProbes == 2 && launch2.greenlight.settingsOpen && launch2.greenlight.settingsTab == "Import"
            && ud.bool(forKey: "importOffered")
        // Launch 3 (after offering): no longer probes or opens Settings
        mainC.settingsOpen = false; mainC.settingsTab = "General"
        let launch3 = App()
        launch3.offerImport()
        let onceOnly = launch3.importProbe == nil && importProbes == 2 && !launch3.greenlight.settingsOpen && launch3.greenlight.settingsTab == "General"
        // No-offer case with Settings already open (repos already exist): leaves Settings alone and marks offered so it stops probing
        ud.removeObject(forKey: "importOffered")
        mainC.settingsTab = "Updates"; mainC.settingsOpen = true
        let launch4 = App()
        responder = { r, _, _ in
            guard r.contains("import-detect") else { return ([], 0) }
            importProbes += 1
            return ([#"{"native":true,"repos":1,"sources":{"orca":true}}"#], 0)
        }
        launch4.offerImport()
        let noOfferDone = spin(until: { launch4.importProbe == nil })
            && importProbes == 3 && launch4.greenlight.settingsOpen && launch4.greenlight.settingsTab == "Updates"
            && ud.bool(forKey: "importOffered")
        // No-offer case with no importable sources: leaves Settings closed and marks offered so it stops probing
        ud.removeObject(forKey: "importOffered")
        mainC.settingsTab = "General"; mainC.settingsOpen = false
        let launch5 = App()
        responder = { r, _, _ in
            guard r.contains("import-detect") else { return ([], 0) }
            importProbes += 1
            return ([#"{"native":true,"repos":0,"sources":{}}"#], 0)
        }
        launch5.offerImport()
        let noSourcesDone = spin(until: { launch5.importProbe == nil })
            && importProbes == 4 && !launch5.greenlight.settingsOpen && launch5.greenlight.settingsTab == "General"
            && ud.bool(forKey: "importOffered")
        check("core: the import offer leaves an open Settings pane alone, asks again next launch, and stops once offered or unneeded",
              firstKept && nextOffered && onceOnly && noOfferDone && noSourcesDone)
    }
    responder = { _, _, _ in ([#"{"schedule":"*/15 * * * *","enabled":true}"#], 0) }
    mainC.loadGreenlightEvery()
    let every15 = spin(until: { !mainC.greenlightEveryLoading }) && mainC.greenlightEvery == 15 && mainC.greenlightEveryNote.isEmpty
    responder = { _, _, _ in ([#"{"schedule":"*/15 * * * *","enabled":false}"#], 0) }
    mainC.loadGreenlightEvery()
    let everyOff = spin(until: { !mainC.greenlightEveryLoading }) && mainC.greenlightEvery == 0
    responder = { _, _, _ in ([], 1) }
    mainC.loadGreenlightEvery(); mainC.setGreenlightEvery(20); mainC.setGreenlightEvery(0)
    // The failed read queues its own note before both saves. Wait for the save result.
    let saveFailed = spin(until: { mainC.greenlightEveryNote.hasPrefix("Couldn't save") })
    check("core: loadGreenlightEvery and setGreenlightEvery update interval and error notes",
          every15 && everyOff && saveFailed)

    // 3. Autonomy: loadAutonomy, setAutonomy, undoAudit, gate
    let autJSON = #"{"auto":["milestone"],"gate":0.4,"kinds":[{"kind":"milestone","eligible":true,"opted":true,"n":5,"right":5,"acc":1.0}],"candidates":[],"recent":[]}"#
    responder = { r, _, _ in
        if r.contains("autonomy.py settings") { return ([autJSON], 0) }
        if r.contains("autonomy.py gate") { return ([#"{"ok": false, "score": 0.1}"#], 1) }
        return ([], 0)
    }
    var qAuto = Question(text: "Set milestone?", options: ["yes", "no"], ping: true); qAuto.answer = "Auto: yes"; qAuto.auto = "aud-1"
    mainC.questions = [qAuto]
    mainC.loadAutonomy()
    mainC.setAutonomy(["--gate", "0.4"])
    mainC.undoAuto(qAuto)
    var gateHeld: Bool?
    mainC.gate("watch", text: "ping?") { ok, _ in gateHeld = !ok }
    responder = { _, _, _ in ([#"{"ok": true, "delivery": "desk"}"#], 0) }
    var gateAllowed: Bool?, gateDelivery: String?
    mainC.gate("watch", text: "ping?") { ok, delivery in gateAllowed = ok; gateDelivery = delivery }
    check("core: autonomy load/set/undoAudit and gate held/allowed work cleanly",
          mainC.autonomy?.gate == 0.4 && mainC.questions.first?.auto == nil
          && mainC.questions.first?.answer?.hasPrefix("Reconsidering:") == true
          && gateHeld == true && gateAllowed == true && gateDelivery == "desk")
    // Two saves in a row read the settings twice: the first read's reply lands after the second's, then again as a failure
    var lateOK = [Bool]()
    for lateRC in [0, 1] {
        var reads = 0
        responder = { r, _, _ in
            guard r.contains("autonomy.py settings") else { return ([], 0) }
            reads += 1
            if reads == 1 { mainC.loadAutonomy(); return ([autJSON], Int32(lateRC)) }
            return ([autJSON.replacingOccurrences(of: "\"gate\":0.4", with: "\"gate\":0.7")], 0)
        }
        mainC.loadAutonomy()
        lateOK.append(reads == 2 && mainC.autonomy?.gate == 0.7 && mainC.autonomyNote.isEmpty)
    }
    check("core: a late reply to an older autonomy read changes nothing", lateOK == [true, true])
    var qOther = qAuto; qOther.id = UUID(); qOther.auto = "aud-2"; qOther.host = isLocalHost(host) ? "other-host" : "local"
    mainC.questions = [qOther]
    let undoFrom = sshLog.count
    mainC.undoAuto(qOther)
    let undos = sshLog[undoFrom...].filter { $0.remote.contains("autonomy.py undo") }
    check("core: Ask again on an auto answer runs autonomy.py undo once, on the host that answered it",
          undos.count == 1 && sameHost(undos[0].host, qOther.host ?? ""))
    var twin = Question(text: "Rebase the twin?", options: ["Rebase"], ping: true, key: "@twin"); twin.host = host
    var twinOther = twin; twinOther.id = UUID(); twinOther.host = qOther.host
    mainC.questions = [twin, twinOther]
    let sentBefore = sshLog.count
    mainC.dismissOn(mainC.waiting, "cleared")  // what Clear all sends (clearInbox skips it under a test run: selftest)
    let dismisses = sshLog[sentBefore...].filter { $0.remote.contains("decisions.py dismiss") }
    let perHost = dismisses.map { d in (hostNorm(d.host), (try? JSONSerialization.jsonObject(with: Data(d.stdin.utf8))) as? [[String: Any]] ?? []) }
    check("core: Clear all dismisses each question on the host that asked it, one call per host: \(perHost.map { "\($0.0)×\($0.1.count)" })",
          perHost.count == 2 && Set(perHost.map(\.0)) == [hostNorm(host), hostNorm(qOther.host ?? "")]
          && perHost.allSatisfy { $0.1.count == 1 && $0.1[0]["reason"] as? String == "cleared" && $0.1[0]["key"] as? String == "@twin" })

    // A Chief turn that fails after decisions.py recorded the answer (an id) leaves it answered: confirmed there, so not back
    var chiefRec = Question(text: "Ship the docs?", options: ["Ship"], ping: true, key: "@chief-rec"); chiefRec.host = host; chiefRec.answer = "Ship"
    var chiefNew = Question(text: "Ship the site?", options: ["Ship"], ping: true, key: "@chief-new"); chiefNew.host = host; chiefNew.answer = "Ship"
    mainC.questions = [chiefRec, chiefNew]
    responder = { r, _, _ in r.contains("chat.py send") ? ([#"{"e":"done","ok":false,"text":"turn failed"}"#], 0) : ([], 0) }
    mainC.send("(Replying to your question: \"Ship the docs?\")\nShip", shown: "Ship", answering: Answering(q: chiefRec, text: "Ship", recorded: true))
    spin(until: { mainC.run == nil })
    mainC.send("(Replying to your question: \"Ship the site?\")\nShip", shown: "Ship", answering: Answering(q: chiefNew, text: "Ship"))
    spin(until: { mainC.run == nil && mainC.questions.first { $0.key == "@chief-new" }?.answer == nil })
    check("core: a failed Chief turn sends back only an answer its host hasn't recorded",
          mainC.questions.first { $0.key == "@chief-rec" }?.answer == "Ship" && mainC.questions.first { $0.key == "@chief-new" }?.answer == nil)
    mainC.questions = []

    mainC.questions = []

    // 4. System One: load, set (swap fallback), key, test
    responder = { r, _, _ in
        if r.contains("decide.py test") { return ([#"{"results":[{"provider":"jev","ok":true,"ms":42},{"provider":"haiku","ok":false,"error":"timeout"}]}"#], 0) }
        return ([#"{"provider":"jev","fallback":"haiku","key":true}"#], 0)
    }
    mainC.loadSystemOne()
    mainC.setSystemOne(provider: "haiku")
    mainC.setSystemOneKey("sk-s1")
    mainC.setSystemOneKey("")
    mainC.testSystemOne()
    let s1TestRes = mainC.s1Test
    responder = { _, _, _ in ([#"{"results":[]}"#], 0) }; mainC.testSystemOne(); let s1Off = mainC.s1Test
    responder = { _, _, _ in ([], 1) }; mainC.testSystemOne(); let s1Fail = mainC.s1Test
    check("core: System One config, fallback swap, key, and test formatting",
          mainC.s1Key && s1TestRes.contains("Jev answered in 42 ms") && s1TestRes.contains("Haiku: timeout")
          && s1Off.contains("Off:") && s1Fail.contains("No answer"))

    // 5. Chat streaming: send + event(start/status/step/step_done/plan/think/text_reset/text/usage/done) + compact + stop + clear + queue
    mainC.light = { _, _ in }
    mainC.attached = [Attached(id: "ws1", label: "ws1", color: .blue, mrs: 1, text: "Workspace ws1")]
    mainC.focus = "the dashboard (list)"
    responder = { r, _, _ in
        if r.contains("chat.py send") {
            return ([
                #"{"e":"start","engine":"claude","model":"claude-opus-5-5"}"#,
                #"{"e":"status","text":"Reading board","thinking":true}"#,
                #"{"e":"step","id":"s1","title":"Ran scan","detail":"d","call":"scan()","input":"full input"}"#,
                #"{"e":"step_done","id":"s1","ok":true,"out":"ok","full":"full output"}"#,
                #"{"e":"plan","done":1,"total":3,"title":"Checking","eta":60}"#,
                #"{"e":"think","delta":"Hmm"}"#,
                #"{"e":"text_reset"}"#,
                #"{"e":"text","delta":"Done.\nOptions: yes | no\n[hexes: ws1]"}"#,
                #"{"e":"usage","context":4200,"tps":28.5,"out":120}"#,
                #"{"e":"done","ok":true,"context":4200,"window":200000,"question_id":"feed-cafe","text":"Done.\nOptions: yes | no\n[hexes: ws1]"}"#,
            ], 0)
        }
        if r.contains("chat.py compact") {
            return ([#"{"e":"done","ok":true,"context":1200,"window":200000,"text":""}"#], 0)
        }
        return ([], 0)
    }
    mainC.send("Check ws1")
    let chatMsg = mainC.msgs.last
    let matchedQ = chatMsg.flatMap { mainC.question(for: $0) }
    let askingHost = mainC.chatHost
    mainC.chatHost = "another-host"
    let keptAskingHost = matchedQ.map { mainC.askedOn($0) == askingHost } == true
    mainC.chatHost = askingHost
    mainC.compact()
    let compactMsg = mainC.msgs.last?.text ?? ""
    check("core: chat streaming handles all event kinds, options, context meter, and compact",
          chatMsg?.text == "Done." && chatMsg?.options == ["yes", "no"] && keptAskingHost && matchedQ?.decisionID == "feed-cafe"
          && mainC.context == 1200 && mainC.window == 200000 && compactMsg.contains("Compacted"))

    for provider in ["codex", "gemini-4-neon-high"] {
        mainC.model = provider
        mainC.context = 8500
        responder = { r, _, _ in
            if r.contains("chat.py compact --model") && r.contains(provider) {
                return ([#"{"e":"done","ok":true,"context":0,"text":"Fresh session."}"#], 0)
            }
            return ([], 1)
        }
        mainC.compact()
        check("core: compact on \(provider) resets the meter and keeps the pending question",
              mainC.context == 0 && mainC.msgs.last?.text == "Fresh session."
              && chatMsg.flatMap { mainC.question(for: $0) }?.decisionID == "feed-cafe")
    }
    mainC.model = "claude-opus-5-5"

    check("core: Claude Compact stays available on return before a new usage report", mainC.context == 0 && mainC.canCompact)

    let waitingBeforeExpired = mainC.waiting.count
    responder = { r, _, _ in
        r.contains("chat.py send") ? ([
            #"{"e":"done","ok":true,"question_status":"expired","text":"Merge #42?\nOptions: Merge | Wait"}"#,
        ], 0) : ([], 0)
    }
    mainC.send("Ask about PR 42")
    check("core: expired question event keeps the reply and creates no answer controls or inbox entry",
          mainC.msgs.last?.text == "Merge #42?" && mainC.msgs.last?.questionExpired == true
          && mainC.msgs.last?.options.isEmpty == true && mainC.waiting.count == waitingBeforeExpired)

    var browsed: [URL] = []
    mainC.browse = { browsed.append($0) }
    responder = { r, _, _ in
        guard r.contains("chat.py send") else { return ([], 0) }
        return ([#"{"e":"text_reset"}"#, #"{"e":"text","delta":"Hmm.\n[open: https://github.com/acme/widgets/pull/6"}"#,  // cut off: never opens
                 #"{"e":"text_reset"}"#, #"{"e":"text","delta":"Opening it.\n[open: https://github.com/acme/widgets/pull/7]"}"#,
                 #"{"e":"text_reset"}"#, #"{"e":"text","delta":"It's open."}"#, #"{"e":"done","ok":true,"text":"It's open."}"#], 0)
    }
    mainC.send("Pop up PR 7")
    let carried = browsed, openMsg = mainC.msgs.last?.text
    responder = { r, _, _ in
        r.contains("chat.py send") ? ([#"{"e":"done","ok":false,"text":"Failed.\n[open: https://github.com/acme/widgets/pull/8]"}"#], 1) : ([], 0)
    }
    mainC.send("Pop up PR 8")
    check("core: [open: URL] opens once a reply finishes, even from a block a later one replaced; a failed reply opens nothing",
          carried == [URL(string: "https://github.com/acme/widgets/pull/7")!] && openMsg == "It's open." && browsed == carried)

    // Chief's `pane.py app …`, mid-reply: claimed on the host, done here, answered there
    var asks: [ChiefAsk] = [], replies: [(remote: String, stdin: String)] = []
    let uiWas = mainC.basementUI, uid = String(repeating: "a", count: 32)
    mainC.basementUI = { q, done in asks.append(q); done(["ok": true, "now": ["tab": "0:2"]]) }
    var claims = 0
    responder = { r, _, s in
        if r.contains("pane.py _ui claim \(uid)") { claims += 1; return claims == 1 ? ([#"{"op":"show","arg":"0:2","opt":""}"#], 0) : ([], 3) }
        if r.contains("pane.py _ui reply") { replies.append((r, s)); return ([], 0) }
        guard r.contains("chat.py send") else { return ([], 0) }
        return ([#"{"e":"ui","id":"\#(uid)"}"#, #"{"e":"ui","id":"\#(uid)"}"#, #"{"e":"ui","id":"$(x)"}"#, #"{"e":"done","ok":true,"text":"It's in front."}"#], 0)
    }
    mainC.send("Show the logs tab")
    check("core: a ui event is claimed by its id, done once however often it's read, and answered; a bad id reaches no host",
          asks.map { $0.arg } == ["0:2"] && asks.first?.looksOnly == false && replies.count == 1 && replies[0].remote.hasSuffix("reply \(uid)")
          && replies[0].stdin.contains(#""ok":true"#) && claims == 2 && !sshLog.contains { $0.remote.contains("$(x)") })
    mainC.basementUI = uiWas
    let uiNo = { (q: [String: Any], looks: Bool, stay: Bool) in ChiefAsk(q, id: uid, looksOnly: looks, stay: stay).refusal(hosts: ["local", "box"]) }
    let uiOn = { (h: String, a: [String]) -> [String: Any] in ["op": "on", "host": h, "argv": a] }
    check("chief ui: a watch only looks, a typing user's display stays put, and another host gets only ls, capture, send and key on a session",
          uiNo(["op": "ls"], true, true) == nil && uiNo(["op": "show"], false, false) == nil && uiNo(["op": "close"], true, false) != nil
          && uiNo(["op": "show"], false, true) != nil && uiNo(["op": "rename"], false, true) == nil && uiNo(["op": "quit"], false, false) != nil
          && uiNo(uiOn("box", ["capture", "mc-1"]), true, false) == nil && uiNo(uiOn("box", ["send", "mc-1", "--text", "x"]), true, false) != nil
          && uiNo(uiOn("box", ["send", "mc-1", "--text", "x"]), false, true) == nil && uiNo(uiOn("evil", ["ls"]), false, false) != nil
          && uiNo(uiOn("box", ["split", "mc-1"]), false, false) != nil && uiNo(uiOn("box", ["key", "--socket", "x"]), false, false) != nil)

    // Chief's [console: …] on a waiting agent: the user answers it in its terminal, the board sees it work, Chief carries on, once
    var consoled: [String] = [], carryOns = 0
    mainC.openConsole = { consoled.append($0) }
    let agentAt = { (st: String) -> [[String: Any]] in
        [["name": "ws-wait", "path": "/w/ws-wait", "agentSessions": ["mc-wait1"], "agent": ["state": st]], ["name": "ws-b", "path": "/w/ws-b", "agent": ["state": "waiting"]]]
    }
    let snap = { (st: String) in mainC.pucks = agentAt(st); mainC.fed(mainC.pucks) }  // as App.queueBuilds: the board, then fed
    responder = { r, _, s in
        if r.contains("dwim.py plan") {  // a board command dwim does alone: nothing reaches Chief, so send() never runs
            return ([#"{"route":"direct","verb":"park","toast":"Parked ws-b","say":"Parked ws-b","actions":[{"verb":"park","ws":"ws-b"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws-b"],"errors":[],"unchanged":[],"undo":"u9","ms":3}"#], 0) }
        guard r.contains("chat.py send") else { return r.contains("autonomy.py gate") ? ([#"{"ok": true}"#], 0) : ([], 0) }
        if s.contains("no longer waiting on them") { carryOns += 1; return ([#"{"e":"done","ok":true,"text":"It moved on. Next, ws-b."}"#], 0) }
        if s.contains("[point]") { return ([#"{"e":"done","ok":true,"text":"Type yes in its terminal.\n[console: mc-wait1]"}"#], 0) }
        return ([#"{"e":"done","ok":true,"text":"ok"}"#], 0)
    }
    snap("working"); mainC.send("[point] not waiting")
    let notWaiting = consoled == ["mc-wait1"] && mainC.pointed == nil  // opened, but nothing to answer
    snap("waiting"); mainC.send("[point] walk me through the blocked ones")
    let armed = consoled.count == 2 && mainC.pointed?.path == "/w/ws-wait"
    mainC.typed(in: "/w/ws-b"); snap("waiting"); snap("working")  // keys in another worktree; then it moves on its own (a prompt timing out)
    let noClaim = carryOns == 0 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] again")
    mainC.typed(in: "/w/ws-wait/"); snap("waiting")
    let typedWaiting = carryOns == 0 && mainC.pointed?.typed != nil
    snap("working")
    let fired = carryOns == 1 && mainC.pointed == nil && mainC.msgs.contains { $0.text == "ws-wait's agent is working again: carrying on." }
        && sshLog.last { $0.stdin.contains("no longer waiting") }?.stdin.contains("they typed in ws-wait's terminal, and its agent is now working") == true
    snap("working"); snap("done")
    let once = carryOns == 1
    snap("waiting"); mainC.send("[point] newer"); mainC.typed(in: "/w/ws-wait"); mainC.send("never mind, next one")
    snap("working")
    let newerDrops = carryOns == 1 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] typed one"); mainC.typed(in: "/w/ws-wait")
    let chatSends = sshLog.filter { $0.remote.contains("chat.py send") }.count
    mainC.questions.removeAll()  // no open question for the words to answer
    mainC.input = "park ws-b"; mainC.submit()  // the composer: a board command dwim does alone drops it too
    let submitDrops = mainC.pointed == nil && sshLog.filter { $0.remote.contains("chat.py send") }.count == chatSends
    snap("working")
    let submitNoFire = carryOns == 1
    // "send …" the page can't read is Chief's as it was at Return: what you typed meanwhile stays a draft, and a late word from the page does nothing
    mainC.input = "a draft"; mainC.sendAsking = "s1"
    mainC.sendRead("send the report to Bob", "s1", nil)
    let sentRaw = sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("send the report to Bob") == true && mainC.input == "a draft"
    let msgsWas = mainC.msgs.count; mainC.sendRead("send the report to Bob", "s1", "Sent.")
    check("runway: an unread “send …” goes to Chief as it was at Return, and the draft typed since stays", sentRaw && mainC.msgs.count == msgsWas)
    let msgsKept = mainC.msgs; mainC.msgs = []  // an earlier reply that asks without a card would have it go to Chief
    let afterReturn = Question(text: "What next?", options: ["Send the notes", "Hold"], ping: false); mainC.questions = [afterReturn]; mainC.sendAsking = "s4"; mainC.sendOpen = nil
    mainC.sendRead("send the notes", "s4", nil)
    check("runway: an unread “send …” doesn't answer a question Chief asked after its Return", mainC.questions.first { $0.id == afterReturn.id }?.answer == nil)
    mainC.sendAsking = "s5"; mainC.sendOpen = afterReturn.id; mainC.sendRead("send the notes", "s5", nil)
    check("runway: with the same question open since its Return, it's that question's answer", mainC.questions.first { $0.id == afterReturn.id }?.answer == "Send the notes")
    mainC.questions = []; mainC.msgs = msgsKept
    do {
        let hadSent = sshLog.count, toChief = { sshLog.dropFirst(hadSent).filter { $0.remote.contains("chat.py send") }.map(\.stdin) + mainC.queue.map(\.text) }
        mainC.input = "send the report to Ann"; mainC.sendRaw = mainC.input; mainC.sendAsking = "s6"
        mainC.submit(); let twice = mainC.fileNote
        mainC.input = "Cancel that request"; mainC.submit(); let held = toChief().isEmpty && mainC.input == "Cancel that request" && !mainC.fileNote.isEmpty
        mainC.sendRead("send the report to Ann", "s6", nil); let first = toChief().count == 1 && mainC.input == "Cancel that request"
        mainC.submit(); mainC.fileNote = ""
        let went = toChief().compactMap { t in ["send the report to Ann", "Cancel that request"].first { t.contains($0) } }
        check("runway: a message sent while the page reads a “send …” stays in the composer, so Chief never hears it first (\(went))",
              twice.isEmpty && held && first && went == ["send the report to Ann", "Cancel that request"] && mainC.input.isEmpty)
    }
    mainC.input = " send ws-q"; mainC.sendAsking = "s2"; mainC.sendRead(" send ws-q", "s2", "Sent.")
    check("runway: a “send …” with a leading space stays out of the history, as any message does", mainC.input.isEmpty && mainC.sent.first?.t != "send ws-q" && mainC.msgs.last?.text == "Sent.")
    // a board command dwim does alone while the pointing reply still runs: that reply opens its console but arms nothing (#350 review)
    let unparked = sshOverride
    var pointing: ((String) -> Void)?
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("[point] slow") { pointing = onLine; return Process() }
        return unparked?(remote, h, stdin, onLine, onExit)
    }
    snap("waiting"); mainC.send("[point] slow")
    let opened = consoled.count
    mainC.input = "park ws-b"; mainC.submit()
    sshOverride = unparked
    pointing?(#"{"e":"done","ok":true,"text":"Type yes in its terminal.\n[console: mc-wait1]"}"#)
    let staleNoArm = pointing != nil && mainC.run == nil && consoled.count == opened + 1 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] by voice"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.ptt = true  // the turn ends without starting a recognizer
    mainC.voice.heard = "captions off"; mainC.voice.turn()
    let commandKeeps = mainC.pointed != nil  // a voice command ("stop" cutting Chief off) isn't a newer message
    mainC.voice.heard = "park ws-b"; mainC.voice.turn()
    let spokenDrops = mainC.pointed == nil
    mainC.voice.ptt = false; mainC.voice.captions = true
    snap("waiting"); mainC.send("[point] asked on the server", on: "devbox"); mainC.typed(in: "/w/ws-wait")  // an inbox answer to another host's Chief
    let armedThere = mainC.pointed?.host == "devbox"
    snap("working")
    let carriedThere = carryOns == 2 && sshLog.last { $0.stdin.contains("no longer waiting") }?.host == "devbox"
    // held: voice mode speaking, then a watch turn in flight; each goes once it's free
    snap("waiting"); mainC.send("[point] voice"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.on = true; mainC.voice.isLive = false; mainC.voice.speaking = 1
    snap("working")
    let heldSpeaking = carryOns == 2 && mainC.pointed?.moved == "working"
    mainC.voice.speaking = 0; mainC.voice.lines = ["The question it just asked, not yet playing"]; snap("working")
    let heldLines = carryOns == 2  // a reply queued to be said holds it too, before `speaking` counts it
    mainC.voice.lines = []; snap("working")
    let afterSpeaking = carryOns == 3 && sshLog.last { $0.stdin.contains("no longer waiting") }?.stdin.hasPrefix(voiceNote) == true
    mainC.voice.isLive = true; mainC.voice.lines = []  // drop the carry-on's own reply, queued to be said
    let liveFree = !mainC.voice.holdsFloor
    mainC.voice.heard = "um"; mainC.voice.lastIn = Date()
    let liveHeld = liveFree && mainC.voice.holdsFloor  // GPT-Live mid-sentence holds it, but not words it never hands off
    mainC.voice.lastIn = Date(timeIntervalSinceNow: -11)
    let liveLetGo = !mainC.voice.holdsFloor
    mainC.voice.heard = ""; mainC.voice.isLive = false
    mainC.voice.on = false
    var parked: ((String) -> Void)?
    let plain = sshOverride
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("Greenlight's watch") { parked = onLine; return Process() }  // in flight until the test finishes it
        return plain?(remote, h, stdin, onLine, onExit)
    }
    snap("waiting"); mainC.send("[point] held by a turn"); mainC.typed(in: "/w/ws-wait")
    mainC.watch = true; mainC.watchedAt = .distantPast; mainC.needs = [:]
    mainC.watched(agentAt("waiting").map { var p = $0; p["state"] = "needs"; return p })
    let watching = parked != nil && mainC.run?.watch == true
    snap("working")
    let heldTurn = carryOns == 3 && mainC.pointed?.moved == "working"
    parked?(#"{"e":"done","ok":true,"text":"(nothing)"}"#)
    sshOverride = plain
    let afterTurn = carryOns == 4 && mainC.pointed == nil
    // a carry-on's next [console: …] waits if they typed in a pane since their answer (it would take their keys); it opens when they didn't
    var carrying: ((String) -> Void)?, carryStdin = ""
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("no longer waiting") { carrying = onLine; carryStdin = stdin; return Process() }
        return plain?(remote, h, stdin, onLine, onExit)
    }
    let nextOne = #"{"e":"done","ok":true,"text":"It moved on. Next, ws-b.\n[console: ws-b]"}"#
    snap("waiting"); mainC.send("[point] guard"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.on = true; mainC.voice.speaking = 1; snap("working")  // moved, but held while voice mode speaks
    let shownBefore = consoled.count
    mainC.typed(in: "/w/ws-wait")  // typing again in its pane (a draft for it) before the carry-on even starts
    mainC.voice.speaking = 0; mainC.voice.on = false; snap("working")
    carrying?(nextOne)
    let keptKeys = carrying != nil && consoled.count == shownBefore && mainC.msgs.last?.text == "Next: ws-b, not opened: you may still be typing in ws-wait's terminal."
        && mainC.pointed?.name == "ws-b"  // still armed: they can open it themselves
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, quiet"); mainC.typed(in: "/w/ws-wait"); snap("working")
    carrying?(nextOne)
    let openedNext = carrying != nil && consoled.last == "ws-b"
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, done")
    mainC.keyAt = Date(timeIntervalSinceNow: -9); mainC.pointed?.typed = mainC.keyAt  // answered 9 s ago, quiet since
    let shownDone = consoled.count
    snap("done")
    let askedDone = carryStdin.contains("has an unsent draft") && carryStdin.contains("is now done")
    carrying?(nextOne)  // done reads like a draft after Esc too: named, not opened
    let namedNext = carrying != nil && askedDone && consoled.count == shownDone && mainC.msgs.last?.text == "Next: ws-b, not opened: you may still be typing in ws-wait's terminal." && mainC.pointed?.name == "ws-b"
    // the last one done: back up to Center, which a finished agent doesn't hold, but keys since their answer do
    let upNow = #"{"e":"done","ok":true,"text":"That was the last.\n[console: @center]"}"#
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, up")
    mainC.keyAt = Date(timeIntervalSinceNow: -9); mainC.pointed?.typed = mainC.keyAt
    snap("done"); carrying?(upNow)
    let wentUp = carrying != nil && carryStdin.contains("[console: @center]") && consoled.last == centerMark && mainC.pointed == nil
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, up, typing"); mainC.typed(in: "/w/ws-wait"); snap("working"); mainC.typed(in: "/w/ws-wait")
    let shownUp = consoled.count
    carrying?(upNow)
    let stayedDown = carrying != nil && consoled.count == shownUp && mainC.msgs.last?.text.hasPrefix("Next: the Center view, not opened") == true
    check("core: Chief's [console: @center] goes up after the last agent, not while you type", wentUp && stayedDown)
    sshOverride = plain
    check("core: [console:] on a waiting agent carries on once the user answers it there (not on its own, another worktree, or after a newer message), once, held while speaking or a turn runs: "
          + "\(notWaiting) \(armed) \(noClaim) \(typedWaiting) \(fired) \(once) \(newerDrops) \(submitDrops) \(submitNoFire) \(staleNoArm) \(commandKeeps) \(spokenDrops) \(armedThere) \(carriedThere) \(heldSpeaking) \(heldLines) \(afterSpeaking) \(liveHeld) \(liveLetGo) \(watching) \(heldTurn) \(afterTurn) \(keptKeys) \(openedNext) \(namedNext)",
          notWaiting && armed && noClaim && typedWaiting && fired && once && newerDrops && submitDrops && submitNoFire && staleNoArm && commandKeeps && spokenDrops && armedThere && carriedThere && heldSpeaking && heldLines && afterSpeaking && liveHeld && liveLetGo && watching && heldTurn && afterTurn && keptKeys && openedNext && namedNext)

    // 6. Watch turn & ping auto/suggest/start
    mainC.pucks = [["name": "ws-watch", "state": "needs", "why": "ci"]]
    responder = { r, _, _ in
        if r.contains("autonomy.py gate") { return ([#"{"ok": true}"#], 0) }
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"(nothing)"}"#], 0) }
        return ([], 0)
    }
    mainC.watched([["name": "ws-old", "state": "working"]])
    mainC.watched([["name": "ws-old", "state": "working"], ["name": "ws-watch", "state": "needs", "why": "ci"]])
    mainC.ping("#start 42")
    let seen42 = mainC.seen() == 42 && mainC.connected
    mainC.ping(#"{"text":"Auto q?\nOptions: a | b","key":"k-auto","auto":{"id":"a9","choice":"a"}}"#)
    mainC.ping(#"{"text":"Sug q?\nOptions: x | y","key":"k-sug","suggest":{"choice":"x","prob":0.88,"count":4,"agree":4}}"#)
    let sugQ = mainC.waiting.first { $0.key == "k-sug" }
    check("core: watchTurn suppresses (nothing), ping parses #start, auto, and suggest",
          seen42 && mainC.questions.contains { $0.auto == "a9" && $0.answer == "Auto: a" }
          && sugQ?.suggest?.choice == "x" && sugQ?.suggest?.count == 4)

    // 7. DWIM direct apply -> undo (success, kept-conflict, failure), pending cancel, fallback, empty actions
    responder = { r, _, _ in
        if r.contains("dwim.py plan") {
            return ([#"{"route":"direct","verb":"park","toast":"Parked ws1","say":"Parked ws1","actions":[{"verb":"park","ws":"ws1"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws1"],"errors":[],"unchanged":[],"undo":"u123","ms":12}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["ws1"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    mainC.dwim("park ws1", source: "chat") { _ in }
    let appliedToast = mainC.latestUndoableToast
    mainC.undoToast(appliedToast?.id)
    let undidMsg = mainC.msgs.last?.text ?? ""

    // Undo failure keeps retry toast; kept-conflict keeps retry toast
    responder = { r, _, _ in
        if r.contains("dwim.py plan") {
            return ([#"{"route":"direct","verb":"hold","toast":"Held ws1","actions":[{"verb":"hold","ws":"ws1"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws1"],"errors":[],"unchanged":[],"undo":"u456","ms":9}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":[],"kept":["ws1"]}"#], 0) }
        return ([], 0)
    }
    mainC.dwim("hold ws1", source: "chat") { _ in }
    mainC.undoToast()
    let keptMsg = mainC.msgs.last?.text ?? ""

    // Fallback to Chief passes verb note
    responder = { _, _, _ in ([#"{"route":"chief","verb":"merge","why":"needs confirmation"}"#], 0) }
    var chiefNote = ""
    mainC.dwim("merge ws1", source: "chat") { chiefNote = $0 }

    // Empty actions shows info toast
    responder = { _, _, _ in ([#"{"route":"direct","verb":"park","toast":"Already parked","actions":[]}"#], 0) }
    mainC.dwim("park ws1", source: "chat") { _ in }

    // Pending launch toast cancelled by undoToast
    responder = { _, _, _ in ([#"{"route":"direct","verb":"fix","launch":true,"toast":"Fixing ws1","actions":[{"verb":"fix","ws":"ws1"}]}"#], 0) }
    mainC.dwim("fix ci ws1", source: "chat") { _ in }
    let hadPending = mainC.toasts.contains { $0.pending }
    mainC.undoToast()
    let cancelledPending = !mainC.toasts.contains { $0.pending }
    check("core: DWIM plan/apply/undo/kept/pending-cancel/fallback/empty flows",
          appliedToast?.undo == "u123" && undidMsg.lowercased().contains("undid")
          && keptMsg.contains("Undo the newer edit") && chiefNote.contains("read this as merge")
          && hadPending && cancelledPending)

    // 8. History key navigation (⌃R, arrows, recall, ⌃U, ⌃W, ⌥., !!)
    mainC.sent = [Sent(t: "run unit tests", at: Date()), Sent(t: "fix lint errors", at: Date())]
    let tv = NSTextView(frame: NSRect(x: 0, y: 0, width: 200, height: 60))
    func ev(_ code: Int, _ ch: String, _ m: NSEvent.ModifierFlags = []) -> NSEvent {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: m, timestamp: 0, windowNumber: 0, context: nil,
                         characters: ch, charactersIgnoringModifiers: ch, isARepeat: false, keyCode: UInt16(code))!
    }
    let openedSearch = mainC.historyKey(ev(kVK_ANSI_R, "r", .control), tv) && mainC.hq == ""
    _ = mainC.historyKey(ev(kVK_DownArrow, ""), tv)
    _ = mainC.historyKey(ev(kVK_UpArrow, ""), tv)
    _ = mainC.historyKey(ev(kVK_Return, "\r"), tv)
    let pickedHist = mainC.input == "run unit tests" && mainC.hq == nil
    mainC.input = "echo !!"; let expanded = mainC.historyKey(ev(kVK_Return, "\r"), tv) && mainC.input == "echo run unit tests"
    tv.string = "hello world"; tv.setSelectedRange(NSRange(location: 11, length: 0))
    _ = mainC.historyKey(ev(kVK_ANSI_W, "w", .control), tv)
    let killedWord = tv.string == "hello "
    _ = mainC.historyKey(ev(kVK_ANSI_U, "u", .control), tv)
    let killedLine = tv.string == ""
    _ = mainC.historyKey(ev(kVK_ANSI_Period, ".", .option), tv)
    let yankedLast = tv.string == "tests"
    mainC.input = ""; let recalled = mainC.recall(0) && mainC.input == "run unit tests" && mainC.recall(-1) && mainC.input == ""
    // ⌃C clears input, or stops active run; Esc closes ⌃R
    mainC.input = "temp"; _ = mainC.historyKey(ev(kVK_ANSI_C, "c", .control), tv)
    let ctrlCCleared = mainC.input.isEmpty
    _ = mainC.historyKey(ev(kVK_ANSI_R, "r", .control), tv)
    _ = mainC.historyKey(ev(kVK_Escape, "\u{1b}"), tv)
    let escClosedSearch = mainC.hq == nil
    check("core: historyKey supports Ctrl-R, arrows, bang expand, Ctrl-W/U/C, Option-. and recall",
          openedSearch && pickedHist && expanded && killedWord && killedLine && yankedLast && recalled && ctrlCCleared && escClosedSearch)

    // 9. reply(to:), choose, submit, failed/stale-backend/reset/console chat events, DWIM errors & early undo
    mainC.questions = []
    mainC.ping(#"{"text":"Ship !9?\nOptions: ship | hold","key":"k-ship"}"#)
    let shipQ = mainC.waiting.first { $0.key == "k-ship" }!
    responder = { _, _, _ in ([#"{"e":"done","ok":true,"text":"Shipped."}"#], 0) }
    mainC.reply(to: "Ship !9?", "ship", questionID: shipQ.id)
    let validReplyAnswered = mainC.waiting.isEmpty
    mainC.reply(to: "Ship !9?", "stale", questionID: UUID())
    let expiredRecorded = mainC.msgs.last?.text.contains("no longer open") == true
    mainC.reply(to: "Ship !9?", "legacy")
    mainC.reply(to: "Freeform alert", "noted", freeform: true)
    let splitQ = Question(text: "- CI green\n\nMerge it?", options: ["merge", "hold"], ping: false)
    mainC.questions.append(splitQ)
    mainC.reply(to: "Merge it?\n\n- CI green", "merge", questionID: splitQ.id, freeform: true)
    let splitAnswered = mainC.waiting.isEmpty && mainC.questions.first { $0.id == splitQ.id }?.answer == "merge"
    mainC.reply(to: "Merge it?\n\n- CI green", "actually hold", questionID: splitQ.id, freeform: true)  // already answered: freeform falls back to send, never expires
    check("core: freeform notification reply closes a reordered [screen] chat Question by questionID and falls back once answered",
          splitAnswered && !(mainC.msgs.last?.text.contains("no longer open") == true))
    mainC.questions = []
    let older = Question(text: "Ship the first run?", options: ["yes", "no"], ping: false)
    let newer = Question(text: "Ship the second run?", options: ["yes", "no"], ping: false)
    mainC.questions.append(contentsOf: [older, newer])
    let olderMsg = Msg(.greenlight, older.text); olderMsg.options = older.options
    let newerMsg = Msg(.greenlight, newer.text); newerMsg.options = newer.options
    mainC.msgs.append(contentsOf: [olderMsg, newerMsg])
    responder = { r, _, _ in r.contains("chat.py send") ? ([#"{"e":"done","ok":true,"text":"Done."}"#], 0) : ([], 0) }
    mainC.choose(olderMsg, "no")
    let onlyOlderAnswered = mainC.questions.first { $0.id == older.id }?.answer == "no"
        && mainC.questions.first { $0.id == newer.id }?.answer == nil
    let olderSent = sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #1: \"Ship the first run?\")\nno") == true
    mainC.choose(newerMsg, "yes")
    let newerAnswered = mainC.questions.first { $0.id == newer.id }?.answer == "yes"
    check("core: each pending chat card answers only its own question and names it for Chief",
          onlyOlderAnswered && olderSent && newerAnswered
          && sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #1: \"Ship the second run?\")\nyes") == true)
    mainC.questions = []
    var sameOld = Question(text: "Which run?", options: ["first", "second"], ping: false)
    var sameNew = Question(text: "Which run?", options: ["first", "second"], ping: false)
    sameOld.decisionID = "feed-cafe"; sameNew.decisionID = "beef-cafe"
    mainC.questions.append(contentsOf: [sameOld, sameNew])
    let sameOldMsg = Msg(.greenlight, sameOld.text); sameOldMsg.options = sameOld.options
    let sameNewMsg = Msg(.greenlight, sameNew.text); sameNewMsg.options = sameNew.options
    mainC.msgs.append(contentsOf: [sameOldMsg, sameNewMsg])
    let mappedDistinctly = mainC.question(for: sameOldMsg)?.id == sameOld.id && mainC.question(for: sameNewMsg)?.id == sameNew.id
    mainC.dismissOn([sameOld])
    let dismissed = sshLog.last { $0.remote.contains("decisions.py dismiss") }.flatMap { $0.stdin.data(using: .utf8) }
        .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [[String: Any]] }?.first
    mainC.choose(sameNewMsg, "second")
    let sameNewSent = sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #2@beef-cafe: \"Which run?\")\nsecond") == true
    let dupRetired = mainC.questions.first { $0.id == sameOld.id }?.answer == "(superseded)" && mainC.waiting.isEmpty
    check("core: answering a duplicate chat card names its record for Chief and retires the older copy",
          mappedDistinctly && sameNewSent && (dismissed?["decision_id"] as? String) == "feed-cafe"
          && (dismissed?["ordinal"] as? Int) == 1 && dupRetired)

    // Exact repeat of a chat question supersedes the older open copy and retracts its banner; reworded copies stay separate
    mainC.questions = []; mainC.retractedBannerIDs = []; mainC.lastBanner = nil
    let prevQuietRetire = ud.bool(forKey: "quiet"); ud.set(false, forKey: "quiet")
    let prevPopoverShown = mainC.popoverShown; mainC.popoverShown = { false }
    var changedHits = 0
    mainC.onQuestionsChanged = { changedHits += 1 }
    let rVer1 = Run("status", on: host)
    let exactVerText = "Started a fresh agent in fix-pr-lookup.\n\nShould I also dispatch a fix so every verifier gets the safety rule?\nOptions: Yes, fix the verifiers | No"
    mainC.finish(rVer1, ok: true,
                 text: exactVerText,
                 questionStatus: "saved", questionID: "ver-copy-1")
    let qVer1 = mainC.waiting.last
    let ver1Banner = mainC.lastBanner?["bannerID"] as? String ?? ""
    let rVer2 = Run("follow-up", on: host)
    mainC.finish(rVer2, ok: true,
                 text: "Started a fresh agent in fix-pr-lookup.\n\nShould I also dispatch a fix so every verifier gets  the safety rule?\nOptions: Yes, fix the verifiers | No",
                 questionStatus: "saved", questionID: "ver-copy-2",
                 supersededQuestionIDs: ["ver-copy-1"])
    let ver1Superseded = mainC.questions.first { $0.id == qVer1?.id }?.answer == "(superseded)"
    let ver1BannerRetracted = !ver1Banner.isEmpty && ver1Banner.hasPrefix("chat:") && mainC.retractedBannerIDs.contains(ver1Banner)
    ud.set(prevQuietRetire, forKey: "quiet"); mainC.popoverShown = prevPopoverShown
    let onlyOneVerifierOpen = mainC.waiting.count == 1 && mainC.waiting.first?.decisionID == "ver-copy-2"
    let rVer3 = Run("in-flight", on: host)  // started before qVer2 was answered
    let rVer3Reword = Run("in-flight-reword", on: host)  // also started before qVer2 was answered
    let rVer3Approve = Run("in-flight-approve", on: host)  // and one that also waits for an approval
    rVer3Approve.approvals = [Approval(id: "0123456789b0", tool: "Bash", what: "orca host list")]
    if let qVer2 = mainC.waiting.first { mainC.answer(qVer2, "Yes, fix the verifiers", send: false) }
    let verifierZeroOpen = mainC.waiting.isEmpty
    // Mid-turn answered repeat: exact repeat of qVer2 (same text, asking paragraph, and options) is suppressed with no reply banner; reworded repeat stays open
    mainC.lastBanner = nil
    let prevQuietMid = ud.bool(forKey: "quiet"); ud.set(false, forKey: "quiet")
    let prevPopMid = mainC.popoverShown; mainC.popoverShown = { false }
    mainC.finish(rVer3, ok: true,
                 text: exactVerText,
                 questionStatus: "saved", questionID: "ver-copy-3",
                 supersededQuestionIDs: ["ver-copy-2"])
    let midTurnSilent = mainC.lastBanner == nil && mainC.waiting.isEmpty && mainC.msgs.last?.options.isEmpty == true
    // The same repeat on a turn that needs an approval still banners, and that banner mustn't offer a reply to the answered question
    mainC.finish(rVer3Approve, ok: true,
                 text: exactVerText,
                 questionStatus: "saved", questionID: "ver-copy-3a",
                 supersededQuestionIDs: ["ver-copy-2"])
    let midTurnNoReply = mainC.lastBanner != nil && mainC.lastBanner?["freeform"] == nil && mainC.lastBanner?["questionID"] == nil
    let midTurnSuppressed = mainC.waiting.isEmpty && mainC.msgs.last?.options.isEmpty == true && midTurnNoReply
    mainC.finish(rVer3Reword, ok: true,
                 text: "Reminder: should I dispatch a fix so every verifier gets the safety rule?\nOptions: Yes, fix the verifiers | No",
                 questionStatus: "saved", questionID: "ver-copy-3b")
    let midTurnRewordKeptOpen = mainC.waiting.count == 1 && mainC.waiting.first?.decisionID == "ver-copy-3b"
    mainC.questions = []
    // Backend already_answered status also drops options without marking questionExpired and without reply-enabled banner
    mainC.lastBanner = nil
    let rVer4 = Run("in-flight-backend", on: host)
    mainC.finish(rVer4, ok: true,
                 text: "Still open: do you need those files back?\nOptions: Yes, try to recover | No, I don't need them",
                 questionStatus: "already_answered", questionID: nil)
    let backendSilent = mainC.lastBanner == nil && mainC.waiting.isEmpty && mainC.msgs.last?.options.isEmpty == true && mainC.msgs.last?.questionExpired == false
    let rVer4Approve = Run("in-flight-backend-approve", on: host)
    rVer4Approve.approvals = [Approval(id: "0123456789b1", tool: "Bash", what: "orca host list")]
    mainC.finish(rVer4Approve, ok: true,
                 text: "Still open: do you need those files back?\nOptions: Yes, try to recover | No, I don't need them",
                 questionStatus: "already_answered", questionID: nil)
    let backendNoReply = mainC.lastBanner != nil && mainC.lastBanner?["freeform"] == nil && mainC.lastBanner?["questionID"] == nil
    ud.set(prevQuietMid, forKey: "quiet"); mainC.popoverShown = prevPopMid
    let backendAlreadyHandled = mainC.waiting.isEmpty && mainC.msgs.last?.options.isEmpty == true && mainC.msgs.last?.questionExpired == false && backendNoReply
    check("quiet: a repeat of a question you already answered posts no banner", midTurnSilent && backendSilent)
    // Different options on the same prompt stay independently open (exact repeats only)
    mainC.questions = []
    mainC.finish(Run("relabel-1", on: host), ok: true, text: "Merge #10?\nOptions: Yes | No", questionStatus: "saved", questionID: "rl-1")
    mainC.finish(Run("relabel-2", on: host), ok: true, text: "Merge #10?\nOptions: Merge | Hold", questionStatus: "saved", questionID: "rl-2")
    let relabelledKeptSeparate = mainC.waiting.count == 2
    // Delayed remote resolve_record arriving during a new turn does NOT set local answeredAt and must NOT suppress a fresh backend-saved question
    mainC.questions = []
    mainC.finish(Run("delay-1", on: host), ok: true, text: "Deploy canary?\nOptions: Yes | No", questionStatus: "saved", questionID: "dl-1")
    let rDelay2 = Run("delay-2", on: host)
    mainC.ping(#"{"ts": 1798406000, "resolve_record": "dl-1", "reason": "answered", "answered": "Yes"}"#)
    mainC.finish(rDelay2, ok: true, text: "Deploy canary?\nOptions: Yes | No", questionStatus: "saved", questionID: "dl-2")
    let delayedDidNotSuppressFresh = mainC.waiting.count == 1 && mainC.waiting.first?.decisionID == "dl-2" && mainC.msgs.last?.options == ["Yes", "No"]
    // Failed queued chat answer after resolve_record(superseded: true) on an exact repeat: answerBack must reopen Q2 so user can retry onto Q3
    mainC.questions = []; mainC.queue = []
    mainC.finish(Run("qfail-0", on: host), ok: true, text: "Fix verifiers?\nOptions: Yes, fix | No", questionStatus: "saved", questionID: "qf-2")
    let qf2 = mainC.waiting.first!
    let rInFlight = Run("qfail-1", on: host)
    mainC.run = rInFlight
    responder = { _, _, _ in (["{\"e\":\"done\",\"ok\":false,\"text\":\"usage limit\"}"], 0) }
    mainC.answer(qf2, "Yes, fix", send: true)  // queued because mainC.run != nil
    mainC.ping(#"{"ts": 1798406200, "resolve_record": "qf-2", "reason": "superseded", "superseded": true, "superseded_by": "qf-3"}"#)
    mainC.finish(rInFlight, ok: true, text: "Fix verifiers?\nOptions: Yes, fix | No",
                 questionStatus: "saved", questionID: "qf-3", supersededQuestionIDs: ["qf-2"])
    let queuedFailedReopened = mainC.waiting.contains { $0.id == qf2.id } && mainC.questions.first { $0.id == qf2.id }?.answer == nil
    // Distinct, reworded, and symbol-differing questions must ALL remain independently open in the app
    let separatePairs: [(String, String)] = [
        ("Merge #10?\nOptions: Yes, merge it | No", "Merge #11?\nOptions: Yes, merge it | No"),
        ("fix-auth is stuck. Should I nudge it?\nOptions: Restart agent | No",
         "Still open: fix-billing is stuck. Should I restart the agent?\nOptions: Restart agent | No"),
        ("hedwig and harry are full. Should I clean them?\nOptions: Yes | No",
         "Should I clean hedwig?\nOptions: Yes | No"),
        ("Staging is up but production is down. Should I restart it?\nOptions: Yes | No",
         "Should I restart staging?\nOptions: Yes | No"),
        ("Delete branch fix-auth?\nOptions: Yes | No",
         "Delete branch fix-auth*?\nOptions: Yes | No"),
        ("Delete ~/tmp?\nOptions: Yes | No",
         "Delete /tmp?\nOptions: Yes | No"),
        ("Set timeout to -1?\nOptions: Yes | No",
         "Set timeout to 1?\nOptions: Yes | No"),
        ("Fix the C++ parser?\nOptions: Yes | No",
         "Fix the C parser?\nOptions: Yes | No"),
    ]
    var distinctKept = true
    for (idx, pair) in separatePairs.enumerated() {
        mainC.questions = []
        mainC.finish(Run("sep-\(idx)-a", on: host), ok: true, text: pair.0, questionStatus: "saved", questionID: "sep-\(idx)-a")
        mainC.finish(Run("sep-\(idx)-b", on: host), ok: true, text: pair.1, questionStatus: "saved", questionID: "sep-\(idx)-b")
        if mainC.waiting.count != 2 { distinctKept = false }
    }
    // Host-sent supersededQuestionIDs still retires the named older copy cleanly
    mainC.questions = []
    mainC.finish(Run("rec-1", on: host), ok: true,
                 text: "Delete old build caches?\nOptions: Yes | No",
                 questionStatus: "saved", questionID: "rec-copy-1")
    mainC.finish(Run("rec-2", on: host), ok: true,
                 text: "Delete old build caches?\nOptions: Yes | No",
                 questionStatus: "saved", questionID: "rec-copy-2",
                 supersededQuestionIDs: ["rec-copy-1"])
    let exactRepeatDeduped = mainC.waiting.count == 1 && mainC.waiting.first?.decisionID == "rec-copy-2"
    // MsgView closed answer presentation + Inbox sections (chat resolved excluded from autoCleared, superseded excluded from answered)
    let pDismiss = MsgView.closedAnswerPresentation("(dismissed)")
    let pSuper = MsgView.closedAnswerPresentation("(superseded)")
    let pRes = MsgView.closedAnswerPresentation("(resolved: stale)")
    let pAns = MsgView.closedAnswerPresentation("Yes, fix the verifiers")
    let viewsOk = pDismiss.icon == "close" && pDismiss.label == "Dismissed without an answer" && pDismiss.value == nil
        && pSuper.icon == "close" && pSuper.label == "Asked again" && pSuper.value == nil
        && pRes.icon == "close" && pRes.label == "No longer open" && pRes.value == nil
        && pAns.icon == "done" && pAns.label == "You answered" && pAns.value == "Yes, fix the verifiers"
    var qChatRes = Question(text: "Stale chat?", options: ["a"], ping: false); qChatRes.answer = "(resolved: stale)"
    var qPingRes = Question(text: "Stale ping?", options: ["a"], ping: true); qPingRes.answer = "(resolved: merged)"
    var qSup = Question(text: "Old copy?", options: ["a"], ping: false); qSup.answer = "(superseded)"
    var qDone = Question(text: "Real?", options: ["a"], ping: false); qDone.answer = "a"
    let secs = Inbox.sections(from: [qChatRes, qPingRes, qSup, qDone])
    let inboxSectionsOk = secs.answered.map(\.id) == [qDone.id] && secs.autoCleared.map(\.id) == [qPingRes.id]
    // Outbox resolve_record retires both pings and chat questions with exact answer/dismissed/superseded state and forwards to L1
    mainC.questions = []; mainC.retractedBannerIDs = []
    var forwardedRIDs = [String]()
    let l1C = Core(session: 1)
    l1C.questions = []
    var l1ChatQ = Question(text: "Deploy L1?", options: ["Yes, deploy L1", "No"], ping: false, kind: "chat")
    l1ChatQ.host = host; l1ChatQ.decisionID = "l1-dec-1"
    l1C.questions.append(l1ChatQ)
    mainC.onResolveRecord = { rid, fromHost, ans, why, dis, sup, ts in
        forwardedRIDs.append(rid)
        l1C.retireRecord(rid, on: fromHost, answer: ans, reason: why, dismissed: dis, superseded: sup, ts: ts)
    }
    mainC.ping(#"{"ts": 1798406100, "record": "ping-ans-1", "text": "ws-x: retry CI?\nOptions: Retry | Skip", "key": "ws-x", "ping_kind": "agent-stuck"}"#)
    mainC.ping(#"{"resolve_record": "ping-ans-1", "reason": "answered", "answered": "Retry"}"#)
    let pingRetiredWithAnswer = mainC.questions.first { $0.record == "ping-ans-1" }?.answer == "Retry" && mainC.waiting.isEmpty
    mainC.ping(#"{"resolve_record": "l1-dec-1", "reason": "answered", "answered": "Yes, deploy L1", "chat": "chat-1"}"#)
    let l1ChatRetired = forwardedRIDs.contains("l1-dec-1")
        && l1C.questions.first { $0.decisionID == "l1-dec-1" }?.answer == "Yes, deploy L1" && l1C.waiting.isEmpty
    // Issue #1177.1: when retireRecord retires the old copy before Core.finish appends its replacement, onQuestionsChanged still fires
    mainC.questions = []
    var preRetiredQ = Question(text: "Ship build?", options: ["Ship", "Hold"], ping: false, kind: "chat")
    preRetiredQ.host = host; preRetiredQ.decisionID = "pre-retire-1"
    mainC.questions.append(preRetiredQ)
    var waitingSnapshots = [Int]()
    mainC.onQuestionsChanged = { waitingSnapshots.append(mainC.waiting.count) }
    let didRetire = mainC.retireRecord("pre-retire-1", on: host, answer: nil, reason: "superseded", dismissed: false, superseded: true)
    mainC.finish(Run("pre-retire-2", on: host), ok: true,
                 text: "Ship build now?\nOptions: Ship | Hold",
                 questionStatus: "saved", questionID: "pre-retire-2",
                 supersededQuestionIDs: ["pre-retire-1"])
    let finishNotifiedAfterPreRetire = didRetire && waitingSnapshots == [0, 1]
        && mainC.waiting.count == 1 && mainC.waiting.first?.decisionID == "pre-retire-2"
    mainC.onQuestionsChanged = {}; mainC.onResolveRecord = { _, _, _, _, _, _, _ in }
    check("core: repeated chat questions supersede older copies, mid-turn repeats drop reply banners, delayed/failed-queued cases preserve open questions, views/inbox filter cleanly, and outbox resolve_record retires pings and L1 chat questions",
          ver1Superseded && ver1BannerRetracted && onlyOneVerifierOpen && verifierZeroOpen
          && midTurnSuppressed && midTurnRewordKeptOpen && backendAlreadyHandled && relabelledKeptSeparate && delayedDidNotSuppressFresh && queuedFailedReopened
          && distinctKept && exactRepeatDeduped
          && viewsOk && inboxSectionsOk && pingRetiredWithAnswer && l1ChatRetired && finishNotifiedAfterPreRetire && changedHits > 0)
    let msgWithOpts = Msg(.greenlight, "Pick one"); msgWithOpts.options = ["a", "b"]
    mainC.msgs.append(msgWithOpts)
    mainC.choose(msgWithOpts, "a")
    // submit with whitespace, with DWIM candidate, and with open chat question
    mainC.input = "   "; mainC.submit()
    mainC.attached = []
    responder = { _, _, _ in ([#"{"route":"direct","verb":"park","toast":"Parked","actions":[]}"#], 0) }
    mainC.input = "park #42"; mainC.submit()
    // Failed step, stale-backend error, [chat: reset], and DWIM apply error + undo failure
    mainC.model = "gemini-4-neon-high"
    responder = { r, _, _ in
        if r.contains("chat.py send") {
            return ([
                #"{"e":"step","id":"s2","title":"Run test","detail":"","call":"pytest"}"#,
                #"{"e":"step_done","id":"s2","ok":false,"out":"fail"}"#,
                #"{"e":"done","ok":false,"text":"There's an issue with the selected model (gemini-4-neon-high)."}"#,
            ], 0)
        }
        return ([], 0)
    }
    mainC.send("Run tests")
    let staleNoteHit = mainC.msgs.last?.text.contains("older than this app") == true
    mainC.model = "claude-opus-5-5"
    responder = { r, _, _ in
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"Fresh.\n[chat: reset]"}"#], 0) }
        return ([], 0)
    }
    mainC.send("Start over")
    // [chat: reset] clears on a later main-queue turn; until it has, a send is queued behind it (clearing > 0)
    let resetCleared = spin { mainC.clearing == 0 } && mainC.msgs.first?.text.hasPrefix("Context cleared") == true
    // DWIM apply error + undo failure retry
    responder = { r, _, _ in
        if r.contains("dwim.py plan") { return ([#"{"route":"direct","verb":"park","toast":"Parked","actions":[{"verb":"park","ws":"a"}]}"#], 0) }
        if r.contains("dwim.py apply") { return ([#"{"done":[],"errors":["locked"],"unchanged":[],"undo":"u-err","ms":5}"#], 0) }
        if r.contains("dwim.py undo") { return ([], 1) }
        return ([], 0)
    }
    mainC.dwim("park a", source: "chat") { _ in }
    let errToast = mainC.toasts.last
    mainC.undoToast(errToast?.id)
    let retryMsg = mainC.msgs.last?.text.contains("Undo didn't finish") == true
    // Queueing while busy + clear(keepQueue: true) + tailOutbox
    var delayedExit: ((Int32) -> Void)?
    sshOverride = { remote, _, _, _, onExit in
        if remote.contains("chat.py send") { delayedExit = onExit } else { onExit(0) }
        return Process()
    }
    mainC.send("first")
    mainC.send("second")
    let queuedWhileBusy = mainC.queue.count == 1
    mainC.stop()
    delayedExit?(1)
    let stoppedMsg = mainC.msgs.contains { $0.text == "Stopped." }
    mainC.input = "send the report to Bob"; mainC.sendAsking = "s3"
    mainC.clear()
    let cleared = mainC.msgs.count, turns = mainC.queue.count; mainC.sendRead("send the report to Bob", "s3", nil)
    check("runway: a “send …” still being read when the chat is cleared never reaches the new one, and stays in the composer",
          mainC.msgs.count == cleared && mainC.queue.count == turns && mainC.run == nil && mainC.input == "send the report to Bob")
    mainC.input = ""
    check("core: reply, choose, submit, stale-backend, reset, DWIM error/retry, and stop/queue flows",
          validReplyAnswered && expiredRecorded && staleNoteHit && resetCleared && errToast?.failed == true && retryMsg && queuedWhileBusy && stoppedMsg)

    // 9a. An inbox ping's reply goes to the Chief on the host that asked it, not the host the chat is switched to, as the bare
    // reply decisions.heard matches there: this chat's focus, --done buttons and --only scope stay for this chat's next turn
    var sends = [(host: String, remote: String, stdin: String)]()
    sshOverride = { remote, h, stdin, onLine, onExit in
        if remote.contains("chat.py send") { sends.append((h, remote, stdin)); onLine(#"{"e":"done","ok":true,"text":"ok"}"#) }
        onExit(0)
        return Process()
    }
    _ = spin { mainC.clearing == 0 && mainC.run == nil }
    let oldChatHost = mainC.chatHost
    mainC.chatHost = "local"
    mainC.focus = "the ledger window"; mainC.focusSent = ""; mainC.doneSince = ["Merge #7: ok"]
    let oldScope = mainC.scope; mainC.scope = { #"["ledger"]"# }
    var remotePing = Question(text: "ws: verifier uncertain", options: ["proceed", "leave it"], ping: true, key: "ws"); remotePing.host = "srv"
    let oldPing = Question(text: "old: merge?", options: ["merge now", "keep waiting"], ping: true, key: "old")  // saved before `host`: the backend's
    mainC.questions += [remotePing, oldPing]
    mainC.answer(remotePing, "proceed")
    let notedThere = mainC.msgs.contains { $0.text.hasPrefix("Answered on srv") }
    _ = spin { mainC.run == nil }
    let bare = sends.first.map { $0.stdin == "(Replying to your question: \"ws: verifier uncertain\")\nproceed" &&
        !$0.remote.contains("--only") && !$0.remote.contains("--done") } ?? false
    let stateKept = mainC.focusSent == "" && mainC.doneSince == ["Merge #7: ok"]
    mainC.answer(oldPing, "merge now")
    _ = spin { mainC.run == nil }
    mainC.send("plain chat")
    _ = spin { mainC.run == nil }
    mainC.scope = oldScope
    mainC.chatHost = oldChatHost
    check("core: a ping's reply runs bare on the host that asked (\(sends.map(\.host))); a ping without a host and plain chat stay here",
          sends.map(\.host) == ["srv", host, "local"] && notedThere && bare && stateKept && sends.last?.remote.contains("--only") == true)

    // 9a2. Cross-host ping replies preserve r.runHost for approvals, follow-up Options:, [chat: reset], host equivalence, and per-host clearingByHost
    do {
        let xh = Core(session: -9096)
        let prevSsh = sshOverride
        defer {
            sshOverride = prevSsh
            try? FileManager.default.removeItem(at: xh.transcriptFile)
            try? FileManager.default.removeItem(at: xh.questionsURL)
        }
        xh.model = "claude-opus-5-5"
        xh.chatHost = "local"
        xh.scope = { #"["ledger"]"# }
        xh.doneSince = ["LocalBtn: ok"]

        // Host equivalence: "" and "local" are the same host; a local-alias ping does not take the cross-host path
        let hostEqOk = sameHost("", "local") && sameHost("local", "") && !sameHost("srv", "local") && !sameHost("srv", "") && sameHost("srv", "srv")
        var xhSends = [(host: String, remote: String, stdin: String)]()
        var xhNews = [String]()
        var replyMode = "plain"
        sshOverride = { remote, h, stdin, onLine, onExit in
            if remote.contains("chat.py new") {
                xhNews.append(h)
                onExit(0)
                return Process()
            }
            if remote.contains("chat.py send") {
                xhSends.append((h, remote, stdin))
                switch replyMode {
                case "approve":
                    onLine(#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","kind":"exec","what":"gh pr merge 1","always":["Bash(gh pr merge:*)"]}]}"#)
                    onLine(#"{"e":"usage","context":99999}"#)
                    onLine(#"{"e":"done","ok":true,"text":"Need ok on srv.","context":99999,"window":128000}"#)
                case "deny":
                    onLine(#"{"e":"approval","items":[{"id":"fedcba987654","tool":"Bash","kind":"exec","what":"git push"}]}"#)
                    onLine(#"{"e":"done","ok":true,"text":"Need push ok on srv."}"#)
                case "options":
                    onLine(#"{"e":"done","ok":true,"text":"Merge #42 too?\nOptions: merge | hold"}"#)
                case "reset":
                    onLine(#"{"e":"done","ok":true,"text":"Resetting remote.\n[chat: reset]"}"#)
                case "plain question":
                    onLine(#"{"e":"done","ok":true,"text":"Want me to look at the gate?\n[screen]\nIt squeaks.","question_status":"saved","question_id":"1a-2b"}"#)
                case "failed":
                    onLine(#"{"e":"done","ok":false,"text":"usage limit"}"#)
                case "expired":
                    onLine(#"{"e":"done","ok":true,"text":"Paint the gate?\nOptions: Today | Never","question_status":"expired"}"#)
                default:
                    onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
                }
            }
            onExit(0)
            return Process()
        }

        var localAliasPing = Question(text: "mac: run build?", options: ["yes", "no"], ping: true, key: "mac")
        localAliasPing.host = ""
        xh.questions.append(localAliasPing)
        xh.answer(localAliasPing, "yes")
        let localAliasSameHost = !xh.msgs.contains { $0.text.hasPrefix("Answered on this Mac") }
            && xhSends.last?.remote.contains("--only") == true
        xh.doneSince = ["LocalBtn: ok"]  // restore after same-host turn consumed it

        // Cross-host approval preserves r.runHost, keeps chatHost's pending approval & context meter intact, and routes approve/always to "srv"
        xh.context = 42_000; xh.window = 200_000
        let localPending = Msg(.greenlight, "local pending")
        localPending.approvals = [Approval(id: "aaaabbbbcccc", tool: "Bash", what: "ls /tmp", kind: "exec")]
        localPending.approvalsAt = Date()
        xh.msgs.append(localPending)
        replyMode = "approve"
        var srvApprovePing = Question(text: "ws: merge pr?", options: ["merge", "wait"], ping: true, key: "ws-app")
        srvApprovePing.host = "srv"
        xh.questions.append(srvApprovePing)
        xh.answer(srvApprovePing, "merge")
        let remoteApproveMsg = xh.msgs.last
        let savedHostRoundTrip = remoteApproveMsg.flatMap { try? JSONEncoder().encode($0.saved) }
            .flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }
            .map(Msg.init)?.host == "srv"
        let meterAndLocalKept = remoteApproveMsg?.host == "srv" && localPending.decided == nil
            && xh.context == 42_000 && xh.window == 200_000
        replyMode = "plain"
        xhSends.removeAll()
        if let m = remoteApproveMsg { xh.approve(m, always: true) }
        let approvedOnSrv = remoteApproveMsg?.decided == "always" && xhSends.count == 1
            && xhSends[0].host == "srv" && xhSends[0].remote.contains("--approve") && xhSends[0].remote.contains("--always")
            && !xhSends[0].remote.contains("--only") && !xhSends[0].remote.contains("--done")
            && xh.doneSince == ["LocalBtn: ok"] && localPending.decided == nil

        // Cross-host deny does not pollute chatHost's doneSince
        replyMode = "deny"
        var srvDenyPing = Question(text: "ws: push?", options: ["push", "no"], ping: true, key: "ws-deny")
        srvDenyPing.host = "srv"
        xh.questions.append(srvDenyPing)
        xh.answer(srvDenyPing, "push")
        let remoteDenyMsg = xh.msgs.last
        if let m = remoteDenyMsg { xh.deny(m) }
        let deniedClean = remoteDenyMsg?.decided == "denied" && xh.doneSince == ["LocalBtn: ok"]
        localPending.decided = "denied"  // clear local pending so queue tests below run freely

        // Typing answers this chat's question only when it is one of the options; other words go to Chief and leave it open
        replyMode = "plain"
        xh.questions = [Question(text: "Mend the fence?", options: ["Today", "Next week"], ping: false)]
        xhSends.removeAll()
        xh.input = "draw me a map"; xh.submit()
        let otherLeftOpen = xhSends.count == 1 && xhSends[0].stdin.hasSuffix("draw me a map") && !xhSends[0].stdin.contains("Replying to")
            && xh.questions[0].answer == nil
        xh.input = "next week."; xh.submit()
        check("core: typing an option answers the open chat question with it; anything else goes to Chief and leaves it open",
              otherLeftOpen && xhSends.count == 2 && xh.questions[0].answer == "Next week")

        // An option typed right after a newer question without options answers that one: it goes as typed, whatever ends the reply
        xh.questions = [Question(text: "Mend the fence?", options: ["Today", "Next week"], ping: false)]
        replyMode = "plain question"
        xh.input = "how is the gate?"; xh.submit()
        let asked = xh.msgs.last
        let savedAsk = asked.flatMap { try? JSONEncoder().encode($0.saved) }.flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
        xhSends.removeAll(); replyMode = "plain"
        xh.send(buttonNote + "Why is twin stuck?", shown: "Why is twin stuck?")  // it answers nothing, nor does a turn that failed
        replyMode = "failed"
        xh.input = "today"; xh.submit()
        let othersLeft = xhSends.count == 2 && xh.questions[0].answer == nil
        xh.input = ""
        replyMode = "plain"; xhSends.removeAll()
        xh.input = "today"; xh.submit()
        check("core: an option typed after a newer question without a card leaves the older card open",
              othersLeft && asked?.text.hasSuffix("It squeaks.") == true && savedAsk?.asksPlainly == true && xhSends.count == 1
              && xhSends[0].stdin.hasSuffix("today") && !xhSends[0].stdin.contains("Replying to") && xh.questions[0].answer == nil)

        // Another card came and went since: the one without a card may still wait, and only chat.py knows
        replyMode = "options"
        xh.input = "what else?"; xh.submit()
        replyMode = "plain"
        xh.input = "merge"; xh.submit()
        let newerClosed = xh.questions.count == 2 && xh.questions[1].answer == "merge"
        xh.input = "ok"; xh.submit()
        xhSends.removeAll()
        xh.input = "today"; xh.submit()
        check("core: a newer card, once closed, doesn't hide the question without a card before it",
              newerClosed && xhSends.count == 1 && !xhSends[0].stdin.contains("Replying to") && xh.questions[0].answer == nil)

        xh.questions = [Question(text: "Mend the fence?", options: ["Today", "Next week"], ping: false)]
        replyMode = "expired"
        xh.input = "how is the gate?"; xh.submit()
        replyMode = "plain"; xhSends.removeAll()
        xh.input = "today"; xh.submit()
        check("core: an option typed after a question that expired as it was asked leaves the older card open",
              xhSends.count == 1 && !xhSends[0].stdin.contains("Replying to") && xh.questions[0].answer == nil)

        // A board command runs at once while an older question waits, but goes to Chief right after one: it may be the answer
        var dwims = 0
        let sshBefore = sshOverride
        sshOverride = { remote, h, stdin, onLine, onExit in
            guard remote.contains("dwim.py") else { return sshBefore!(remote, h, stdin, onLine, onExit) }
            dwims += 1; onExit(1); return Process()
        }
        xh.input = "park the two auth ones"; xh.submit()
        let ranAtOnce = dwims == 1 && xh.questions[0].answer == nil
        replyMode = "options"
        xh.input = "what now?"; xh.submit()
        xhSends.removeAll()
        replyMode = "plain"
        xh.input = "park the two auth ones"; xh.submit()
        check("core: an open question holds back a board command only right after it was asked",
              ranAtOnce && dwims == 1 && xhSends.count == 1 && xhSends[0].stdin.hasSuffix("park the two auth ones"))
        for q in xh.questions.indices { xh.questions[q].answer = "(dismissed)" }  // with no card open at all
        replyMode = "plain question"
        xh.input = "and the gate?"; xh.submit()
        xhSends.removeAll()
        replyMode = "plain"
        xh.input = "hold it"; xh.submit()
        check("core: what looks like a board command right after a question without a card goes to Chief",
              dwims == 1 && xhSends.count == 1 && xhSends[0].stdin.hasSuffix("hold it"))
        replyMode = "options"
        xh.input = "what next?"; xh.submit()
        replyMode = "plain"
        xh.input = "is it green?"; xh.submit()
        xh.input = "hold"; xh.submit()
        check("core: a card's option that is also a board command answers the card",
              dwims == 1 && xh.questions.last?.answer == "hold")
        sshOverride = sshBefore
        xh.questions = []

        // Cross-host follow-up Options: propagates host, does not hijack chatHost submit(), and routes choose() to "srv" without closing chatHost questions
        replyMode = "options"
        var srvOptPing = Question(text: "ws: check?", options: ["go", "stop"], ping: true, key: "ws-opt")
        srvOptPing.host = "srv"
        xh.questions.append(srvOptPing)
        xh.answer(srvOptPing, "go")
        let followMsg = xh.msgs.last
        let followQ = followMsg.flatMap { xh.question(for: $0) }
        replyMode = "plain"
        xhSends.removeAll()
        xh.input = "local composer message"
        xh.submit()
        let submitStayedLocal = xhSends.count == 1 && xhSends[0].host == "local"
            && xhSends[0].remote.contains("--only") && xh.questions.first { $0.id == followQ?.id }?.answer == nil
        let localChatQ = Question(text: "Local choice?", options: ["a", "b"], ping: false)
        xh.questions.append(localChatQ)
        xhSends.removeAll()
        if let m = followMsg { xh.choose(m, "merge") }
        let followRouted = followMsg?.host == "srv" && followQ?.host == "srv" && followQ?.ping == false
            && xhSends.count == 1 && xhSends[0].host == "srv"
            && xhSends[0].stdin == "(Replying to your chat question #1: \"Merge #42 too?\")\nmerge"
            && xh.questions.first { $0.id == localChatQ.id }?.answer == nil

        // Cross-host [chat: reset] does not clear chatHost
        xhNews.removeAll()
        replyMode = "reset"
        var srvResetPing = Question(text: "ws: reset?", options: ["yes", "no"], ping: true, key: "ws-rst")
        srvResetPing.host = "srv"
        xh.questions.append(srvResetPing)
        xh.answer(srvResetPing, "yes")
        RunLoop.main.run(until: Date() + 0.05)
        let resetIgnored = xhNews.isEmpty && xh.clearing == 0
            && xh.msgs.first?.text.hasPrefix("Context cleared") != true

        // Per-host clearingByHost: answering a "srv" ping while "srv" is clearing queues it,
        // without blocking "local" chat sends, and drains once "srv"'s `chat.py new` exits
        var srvNewExit: ((Int32) -> Void)?
        xhSends.removeAll()
        sshOverride = { remote, h, stdin, onLine, onExit in
            if remote.contains("chat.py new") {
                if h == "srv" { srvNewExit = onExit } else { onExit(0) }
                return Process()
            }
            if remote.contains("chat.py send") {
                xhSends.append((h, remote, stdin))
                onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
            }
            onExit(0)
            return Process()
        }
        xh.chatHost = "srv"
        xh.switchProject(to: "local", label: "mac-app")
        let clearStates = xh.clearing == 0 && xh.clearingCount(on: "srv") == 1 && srvNewExit != nil
        var clearRacePing = Question(text: "ws: still clearing?", options: ["ok", "no"], ping: true, key: "ws-clr")
        clearRacePing.host = "srv"
        xh.questions.append(clearRacePing)
        xh.answer(clearRacePing, "ok")
        let queuedForSrv = xh.queue.count == 1 && xhSends.isEmpty
        xh.queue.append(Core.Queued(text: "queued local while srv clears"))
        xh.next()  // must skip the clearing "srv" item and run the queued "local" turn
        let localNotBlocked = xhSends.map(\.host) == ["local"] && xh.queue.count == 1 && xh.queue.first?.on == "srv"
        srvNewExit?(0)
        let srvDrainedAfterNew = xh.clearingCount(on: "srv") == 0 && xh.queue.isEmpty && xhSends.map(\.host) == ["local", "srv"]

        check("core: cross-host approvals/deny/Options/submit/reset, host equivalence, and per-host clearingByHost (\(hostEqOk),\(localAliasSameHost),\(savedHostRoundTrip),\(meterAndLocalKept),\(approvedOnSrv),\(deniedClean),\(submitStayedLocal),\(followRouted),\(resetIgnored),\(clearStates),\(queuedForSrv),\(localNotBlocked),\(srvDrainedAfterNew))",
              hostEqOk && localAliasSameHost && savedHostRoundTrip && meterAndLocalKept && approvedOnSrv
              && deniedClean && submitStayedLocal && followRouted && resetIgnored && clearStates && queuedForSrv && localNotBlocked && srvDrainedAfterNew)
    }

    // 9b. Turns that outlive the app: the "turn" id is kept until the reply, a dropped connection follows the turn again,
    // a relaunch picks it up (or notes it's gone), and quitting leaves it for the next launch
    let tid = String(repeating: "ab", count: 16)
    var follows = 0
    var followReply: (lines: [String], code: Int32) = ([], 0)
    var pendingMidTurn = false
    Core.refollowDelay = 0
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py send") {
            onLine(#"{"e":"turn","id":"\#(tid)"}"#)
            onLine("Last login: from the shell")  // not the turn's: follow never sends it
            onLine(#"{"e":"step","id":"s1","title":"Looking","detail":"","call":""}"#)
            pendingMidTurn = (ud.dictionary(forKey: mainC.pendingKey)?["id"] as? String) == tid
            onLine(#"{"e":"step","id":"s2","title":"Reading","detail":{"a":1}"#)  // cut off by the drop, at a "}" even
            onExit(255)  // the connection drops before the reply
        } else if remote.contains("chat.py follow") {
            follows += 1
            for l in followReply.lines { onLine(l) }
            onExit(followReply.code)
        } else { onExit(0) }
        return Process()
    }
    followReply = ([#"{"e":"step","id":"s1","title":"Looking","detail":"","call":""}"#, #"{"e":"step","id":"s2","title":"Reading","detail":"","call":""}"#,
                    #"{"e":"done","ok":true,"text":"Back."}"#], 0)
    let wasVerbose = mainC.verbose
    mainC.verbose = true; mainC.feed.clear()
    mainC.send("A long one")
    RunLoop.main.run(until: Date() + 0.1)
    let refollowed = follows == 1 && mainC.msgs.last?.text == "Back." && mainC.msgs.last?.steps.map(\.id) == ["s1", "s2"]  // s1 once, s2 whole
        && sshLog.contains { $0.remote.contains("follow '\(tid)'") || $0.remote.contains("follow \(tid)") }
        && mainC.feed.lines.filter { $0.kind == .call && $0.text.contains("Looking") }.count == 1  // the replayed step isn't logged again
    mainC.verbose = wasVerbose
    let clearedAfterReply = ud.dictionary(forKey: mainC.pendingKey) == nil && mainC.run == nil
    // a long turn through more drops than the tries: each follow brings something new, so the tries start over
    let followOverride = sshOverride
    var drops = 0
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py send") {
            onLine(#"{"e":"turn","id":"\#(tid)"}"#)
            onExit(255)
        } else if remote.contains("chat.py follow") {
            drops += 1
            for k in 0..<drops { onLine(#"{"e":"status","text":"step \#(k)"}"#) }  // the log so far, one line longer each time
            if drops > 6 { onLine(#"{"e":"done","ok":true,"text":"Made it."}"#); onExit(0) } else { onExit(255) }
        } else { onExit(0) }
        return Process()
    }
    mainC.send("Very long")
    RunLoop.main.run(until: Date() + 0.2)
    let triesReset = drops == 7 && mainC.msgs.last?.text == "Made it."
    sshOverride = followOverride
    followReply = ([], 255)  // the host stays away: five tries, then lost, but the id stays for the next launch
    follows = 0
    mainC.send("Another")
    RunLoop.main.run(until: Date() + 0.2)
    let gaveUp = follows == 5 && mainC.msgs.last?.text == Core.lostText(mainC.chatHost, 255) && mainC.run == nil
        && (ud.dictionary(forKey: mainC.lostKey)?["id"] as? String) == tid
    // the next sends take over pendingKey: one fails before its "turn" (the host still away), one is refused there
    sshOverride = { _, _, _, _, onExit in onExit(255); return Process() }
    mainC.send("While away")
    RunLoop.main.run(until: Date() + 0.05)
    sshOverride = { _, _, _, onLine, onExit in
        onLine(#"{"e":"turn","id":"\#(String(repeating: "cd", count: 16))"}"#)
        onLine(#"{"e":"done","ok":false,"text":"Another message is still running in this chat."}"#)
        onExit(0)
        return Process()
    }
    mainC.send("Back again")
    RunLoop.main.run(until: Date() + 0.05)
    let lostKept = (ud.dictionary(forKey: mainC.lostKey)?["id"] as? String) == tid && mainC.run == nil
    sshOverride = followOverride
    followReply = ([#"{"e":"done","ok":true,"text":"The lost one."}"#], 0)
    mainC.resumeTurn()  // the next launch
    RunLoop.main.run(until: Date() + 0.05)
    let lostResumed = mainC.msgs.last?.text == "The lost one." && ud.dictionary(forKey: mainC.lostKey) == nil
        && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": tid, "question": "From before", "watch": false, "checkIn": false], forKey: mainC.pendingKey)
    followReply = ([#"{"e":"done","ok":true,"text":"Resumed."}"#], 0)
    mainC.resumeTurn()
    RunLoop.main.run(until: Date() + 0.05)
    let resumed = mainC.msgs.last?.text == "Resumed." && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": tid, "question": "Pruned", "watch": false, "checkIn": false], forKey: mainC.pendingKey)
    followReply = ([], 3)
    mainC.resumeTurn()
    let goneNoted = mainC.msgs.last?.text.contains("is gone") == true && mainC.run == nil && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": "../../etc", "question": "Bad"], forKey: mainC.pendingKey)
    follows = 0
    mainC.resumeTurn()
    let badIdIgnored = mainC.run == nil && follows == 0 && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.removeObject(forKey: mainC.pendingKey)
    Core.quitting = true  // the app quits mid-turn: nothing is finished, the id stays for the next launch
    mainC.send("Quitting")
    let keptForRelaunch = mainC.run != nil && (ud.dictionary(forKey: mainC.pendingKey)?["id"] as? String) == tid
    Core.quitting = false
    ud.set(["id": tid], forKey: mainC.lostKey)
    mainC.clear()
    let clearForgets = ud.dictionary(forKey: mainC.pendingKey) == nil && ud.dictionary(forKey: mainC.lostKey) == nil
    Core.refollowDelay = 2.0
    check("core: turns keep their id until the reply, follow again after a drop, resume after a relaunch, and survive quitting",
          pendingMidTurn && refollowed && clearedAfterReply && triesReset && gaveUp && lostKept && lostResumed && resumed && goneNoted && badIdIgnored && keptForRelaunch && clearForgets)

    // 10. Additional Core branches: error notes, inbox R/1/Up keys, question(for:) fallback, tailOutbox, voice-on DWIM, checkInTurn
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    responder = { _, _, _ in ([], 1) }
    mainC.loadAutonomy(); mainC.setAutonomy(["--gate", "0.5"]); mainC.undoAudit("bad")
    let autErr = mainC.autonomyNote.contains("Couldn't")
    mainC.setSystemOne(provider: "jev")
    responder = { _, _, _ in ([#"{"provider":"local","fallback":"","key":false}"#], 0) }
    mainC.loadSystemOne()
    let s1WriteErr = mainC.s1Note.contains("Couldn't save")
    // inboxKey R, digit 1, Up arrow
    mainC.questions = []
    mainC.ping(#"{"text":"First?\nOptions: go | stay","key":"k1"}"#)
    mainC.ping(#"{"text":"Second?\nOptions: a | b","key":"k2"}"#)
    _ = mainC.inboxKey(ev(kVK_DownArrow, ""))
    _ = mainC.inboxKey(ev(kVK_UpArrow, ""))
    let openedReply = mainC.inboxKey(ev(kVK_ANSI_R, "r")) && mainC.replyingTo != nil
    responder = { _, _, _ in ([#"{"e":"done","ok":true,"text":"Ok"}"#], 0) }
    let pickedDigit = mainC.inboxKey(ev(kVK_ANSI_1, "1")) && mainC.waiting.count == 1
    // question(for:) fallback by options when text differs
    mainC.questions.append(Question(text: "Original wording", options: ["optA", "optB"], ping: false))
    let reworded = Msg(.greenlight, "Reworded"); reworded.options = ["optA", "optB"]
    mainC.msgs.append(reworded)
    let matchedFallback = mainC.question(for: reworded)?.text == "Original wording"
    // tailOutbox + DWIM with voice.on = true
    var tailCmd = ""
    responder = { r, _, _ in
        if r.contains("outbox.jsonl") { tailCmd = r; return (["#start 5", #"{"text":"Tailed ping?","key":"kt"}"#], 0) }
        if r.contains("dwim.py plan") { return ([#"{"route":"direct","verb":"park","toast":"Parked v","say":"Parked v","actions":[{"verb":"park","ws":"v"}]}"#], 0) }
        if r.contains("dwim.py apply") { return ([#"{"done":["v"],"errors":[],"unchanged":[],"undo":"uv1","ms":4}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["v"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    var hostBack = 0
    mainC.onHostBack = { hostBack += 1 }
    mainC.tailOutbox()
    mainC.ping("#start 5 5", from: "another-host")
    check("core: the main host answering a new connection is told once, another host's isn't (its lost terminals reconnect)", hostBack == 1)
    mainC.onHostBack = {}
    mainC.voice.on = true; mainC.voice.isLive = false
    mainC.dwim("park v", source: "voice") { _ in }
    mainC.undoToast()
    mainC.voice.on = false
    // checkIn() when idle past threshold (if atMac)
    mainC.checkInMins = 1; mainC.lastActive = Date(timeIntervalSinceNow: -120); mainC.checkedIn = false
    responder = { _, _, _ in ([#"{"ok": true}"#], 0) }
    mainC.checkIn()
    check("core: error notes, inbox R/1/Up, question fallback, tailOutbox, and voice-on DWIM paths",
          autErr && s1WriteErr && openedReply && pickedDigit && matchedFallback && mainC.waiting.contains { $0.key == "kt" })
    // its command, on an empty outbox: quitting ends the shell, and in bash too that must be tail itself, not tail's parent
    let quiet = FileManager.default.temporaryDirectory.appendingPathComponent("gl-outbox-\(UUID().uuidString)")
    let tailSh = Process(), tailName = Pipe(), tailPs = Process()
    tailSh.executableURL = URL(fileURLWithPath: "/bin/bash")
    tailSh.arguments = ["-c", "f=\(shellQuote(quiet.path)); " + (tailCmd.range(of: "outbox.jsonl; ").map { String(tailCmd[$0.upperBound...]) } ?? "")]
    let tailOut = Pipe(); tailSh.standardOutput = tailOut; tailSh.standardInput = FileHandle.nullDevice
    try? tailSh.run()
    _ = tailOut.fileHandleForReading.availableData  // "#start": tail comes next
    Thread.sleep(forTimeInterval: 0.5)
    tailPs.executableURL = URL(fileURLWithPath: "/bin/ps")
    tailPs.arguments = ["-o", "comm=", "-p", "\(tailSh.processIdentifier)"]; tailPs.standardOutput = tailName
    try? tailPs.run()
    let tailComm = String(decoding: tailName.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
    tailSh.terminate(); try? FileManager.default.removeItem(at: quiet)
    check("core: quitting ends the outbox's tail under a bash login shell too", tailComm.contains("tail"))
    // an open chat question asked since the last action holds the check-in; a ping, another host's, an answered one or an older one doesn't.
    // checkInHeld is both of checkIn()'s guards (checkIn() itself also needs real HID input in the last 2 minutes, so it can't be driven here)
    mainC.questions = []; mainC.lastActive = Date(timeIntervalSinceNow: -120)
    let freeBefore = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.questions.append(Question(text: "Ping?", options: ["a"], ping: true))
    let pingFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    var elsewhere = Question(text: "Other host?", options: ["a", "b"], ping: false); elsewhere.host = "elsewhere.invalid"
    mainC.questions.append(elsewhere)
    let otherHostFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.questions.append(Question(text: "Next?", options: ["x", "y"], ping: false))
    let holds = mainC.hasOpenChatQuestion && mainC.checkInHeld
    mainC.lastActive = Date()
    let olderFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.lastActive = Date(timeIntervalSinceNow: -120)  // back before the question, so only the answer can free it
    mainC.questions = mainC.questions.map { var q = $0; q.answer = "x"; return q }
    let answeredFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    check("core: an open chat question holds the idle check-in",
          freeBefore && pingFree && otherHostFree && holds && olderFree && answeredFree)

    // 11. RulesStore full sshOverride lifecycle + Core helpers (localShown, hostPending, shortcut, showDockIcon, pasteFiles, maxTotal, gemini-4-neon migration)
    var removedStdin = [String]()
    var removeErr = false
    responder = { r, _, s in
        if r.contains("task 'repos'") {
            return ([#"{"repos":[{"name":"widgets","path":"acme/widgets","checkout":"/srv/widgets"}],"registered":["/srv/widgets","/srv/local-only","/srv/bare-app/.bare"],"ade":"native"}"#], 0)
        }
        if r.contains("task 'repo-remove'") {
            removedStdin.append(s)
            if removeErr { return ([#"{"error":"repo 'local-only' names 2 registered repos"}"#], 0) }
            return ([#"{"ok":true,"repo":"widgets","unregistered":["/srv/widgets"],"removed_config":["lifecycle"],"still_in_ade":false}"#], 0)
        }
        if r.contains("instructions-") { return ([#"{"text":"Be brief"}"#], 0) }
        if r.contains("memory-") { return ([#"{"notes":[{"name":"n1","text":"hello"}]}"#], 0) }
        if r.contains("lifecycle-") { return ([#"{"stages":[{"key":"ci","req":"ci","done":"ci"}],"options":{},"rules":"","intro":"","source":"default","builtins":{"ci":"CI"}}"#], 0) }
        if r.contains("autorun-") { return ([#"{"on":{"ci":0},"kinds":[{"kind":"ci","when":"fail","gates":["a"]}]}"#], 0) }
        if r.contains("prompt-") { return ([#"{"kind":"review","text":"Mine","default":"Def","own":true,"vars":["mr"]}"#], 0) }
        if r.contains("repo-config-") { return ([#"{"keys":[{"key":"name","value":"Widgets","source":"repo","kind":"text","repo":"Widgets"},{"key":"appearance.theme","value":"night","source":"repo","kind":"enum","choices":["forest","night","phosphor"],"repo":"night"}],"warnings":[],"files":[".greenlight/config.json"]}"#], 0) }
        return ([], 0)
    }
    let rs = RulesStore()
    rs.load(); rs.setAuto("ci", 0); rs.reviewOwn = true; rs.review = "Custom"; rs.saveReview()
    rs.save(); rs.reset(); rs.saveInstructions(); rs.note = "n1"; rs.noteText = "body"; rs.saveNote(); rs.deleteNote()
    let loadedBoth = rs.repos.contains("widgets") && rs.repos.contains("local-only") && rs.repoCheckouts["widgets"] == "/srv/widgets" && rs.adeBackend == "native"
        && rs.repos.contains("bare-app") && !rs.repos.contains(".bare") && rs.repoCheckouts["bare-app"] == "/srv/bare-app/.bare"
    removeErr = true
    var errCallbackHit = false
    rs.removeRepo("local-only") { _ in errCallbackHit = true }
    let keptOnErr = !errCallbackHit && rs.repos.contains("local-only") && rs.projNote.contains("2 registered repos")
    removeErr = false
    var removedNote: String?
    rs.pick("widgets")
    rs.removeRepo("widgets") { removedNote = $0 }
    let removedOk = removedNote == "" && !rs.repos.contains("widgets") && rs.repoPaths["widgets"] == nil
        && rs.repoCheckouts["widgets"] == nil && rs.repo.isEmpty
        && (removedStdin.last?.contains("/srv/widgets") ?? false) && (removedStdin.last?.contains("acme/widgets") ?? false)

    // 11a. RulesStore.gotReview & saveReview preserve read-only inherited prompt/agent metadata without falsely marking them own
    var inheritedCalls = [(String, String)]()
    responder = { r, _, s in
        inheritedCalls.append((r, s))
        if r.contains("prompt-get") {
            return ([#"{"kind":"review","text":"","default":"Bundled","own":false,"vars":["mr"],"model":"","effort":"","inherited_from":"app","inherited_text":"Bare review\n","inherited_agent_from":"app","inherited_model":"claude-opus-5-5","inherited_effort":"low"}"#], 0)
        }
        if r.contains("prompt-agent-set") || r.contains("prompt-set") {
            return ([#"{"kind":"review","text":"","default":"Bundled","own":false,"vars":["mr"],"model":"codex:gpt-5.5","effort":"high","inherited_from":"app","inherited_text":"Bare review\n"}"#], 0)
        }
        return ([], 0)
    }
    let inhStore = RulesStore()
    inhStore.repo = "acme/app"; inhStore.kind = "review"
    inhStore.getPrompt()
    let inhLoaded = !inhStore.reviewOwn && inhStore.review.isEmpty && inhStore.promptModel.isEmpty && !inhStore.promptEdited
        && inhStore.reviewInheritedFrom == "app" && inhStore.reviewInheritedText == "Bare review\n"
        && inhStore.promptInheritedAgentFrom == "app" && inhStore.promptInheritedModel == "claude-opus-5-5" && inhStore.promptInheritedEffort == "low"
    inhStore.promptModel = "codex:gpt-5.5"; inhStore.promptEffort = "high"
    inhStore.saveReview()
    let sentPromptSet = inheritedCalls.first { $0.0.contains("prompt-set") }
    let inhSaved = (sentPromptSet?.0.contains("acme/app/review") ?? false) && sentPromptSet?.1 == ""
        && !inhStore.reviewOwn && inhStore.reviewInheritedFrom == "app"
        && inhStore.promptModel == "codex:gpt-5.5" && inhStore.promptInheritedModel.isEmpty
        && inhStore.status.contains("Saved; still inheriting the prompt from app")
    inhStore.gotReview(["kind": "review", "text": "Own", "default": "Bundled", "own": true, "vars": ["mr"], "model": "", "effort": ""])
    inhStore.reviewOwn = false
    inhStore.saveReview()
    let inhCleared = !inhStore.reviewOwn && inhStore.status.contains("Cleared this repo’s prompt; still inheriting from app")
    check("RulesStore preserves inherited prompt/agent metadata separately from own overrides on load, partial save, and reset", inhLoaded && inhSaved && inhCleared)

    // 11b. RepoConfigKey decoding/text (CFBoolean vs NSNumber int), RulesStore.gotConfig/setConfig, sequence guard, draft preservation & error/mirror status
    let numKey = RepoConfigKey(["key": "k", "value": NSNumber(value: 1), "source": "repo", "kind": "text"])
    let boolKey = RepoConfigKey(["key": "b", "value": NSNumber(value: true), "source": "repo", "kind": "bool"])
    let nullKey = RepoConfigKey(["key": "n", "value": NSNull(), "source": "unset", "kind": "text"])
    check("repo-config: RepoConfigKey.text distinguishes CFBoolean from NSNumber int and formats null",
          numKey.value == "1" && boolKey.value == "true" && nullKey.value == "")

    let lookKey = RepoConfigKey(["key": "look", "kind": "json", "source": "you", "value": ["dark": ["accent": "#c0ffee", "strip": "#112233"]],
                                 "repo": ["dark": ["strip": "#112233"]], "yours": ["dark": ["accent": "#c0ffee"]]])
    let repoLook = RepoConfigKey(["key": "look", "kind": "json", "source": "repo", "value": ["strip": "#112233"], "repo": ["strip": "#112233"]])
    check("repo-config: a layered object shows what's in use, and its field edits only your part",
          lookKey.editable == ##"{"dark":{"accent":"#c0ffee"}}"## && lookKey.value.contains("strip") && repoLook.editable.isEmpty && numKey.editable == "1")

    var pendingCfgDone: ((RPCResult) -> Void)?
    var deferReset = false
    var pendingResetDone: ((RPCResult) -> Void)?
    final class CfgExec: RemoteExecutor {
        let onRun: (String, String, String, @escaping (RPCResult) -> Void) -> Void
        init(_ onRun: @escaping (String, String, String, @escaping (RPCResult) -> Void) -> Void) { self.onRun = onRun }
        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
            onRun(remote, h, stdin, onFinish); return Process()
        }
        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process {
            onFinish(RPCResult(stdout: "", exitCode: 0)); return Process()
        }
    }
    var mirrorWrites = [[String: Any]]()
    let cfgExec = CfgExec { cmd, h, stdin, done in
        if cmd.contains("host-set") {
            done(RPCResult(stdout: #"{"error":"host-set refused"}"#, exitCode: 0))
            return
        }
        if cmd.contains("repo-config-get") {
            pendingCfgDone = done
            return
        }
        if cmd.contains("repo-config-mirror") && h == "local" {
            mirrorWrites.append((try? JSONSerialization.jsonObject(with: Data(stdin.utf8))) as? [String: Any] ?? [:])
            done(RPCResult(stdout: #"{"error":"disk full"}"#, exitCode: 0))
            return
        }
        if cmd.contains("repo-config-set") {
            if h == "local" {
                mirrorWrites.append([:])
                done(RPCResult(stdout: #"{"error":"unguarded local write"}"#, exitCode: 0))
                return
            }
            if deferReset && stdin.contains("\"reset\":true") {
                pendingResetDone = done
                return
            }
            if stdin.contains("\"pink\"") {
                done(RPCResult(stdout: #"{"error":"appearance.theme: expected one of forest, night, phosphor"}"#, exitCode: 0))
                return
            }
            if stdin.contains("\"reset\":true") {
                if stdin.contains("\"key\":\"host\"") {
                    done(RPCResult(stdout: #"{"identity":"github.com/acme/widgets","keys":[{"key":"host","value":"","source":"unset","kind":"text"}],"warnings":[],"files":[".greenlight/config.json"]}"#, exitCode: 0))
                    return
                }
                if stdin.contains("\"key\":\"shared\"") {
                    done(RPCResult(stdout: #"{"identity":"","keys":[{"key":"shared","value":"s","source":"you","kind":"text","yours":"s"}],"warnings":[],"files":[".greenlight/config.json"]}"#, exitCode: 0))
                    return
                }
                done(RPCResult(stdout: #"{"keys":[{"key":"name","value":"Widgets","source":"repo","kind":"text","repo":"Widgets"}],"warnings":[],"files":[".greenlight/config.json"]}"#, exitCode: 0))
                return
            }
            done(RPCResult(stdout: #"{"identity":"github.com/acme/widgets","keys":[{"key":"name","value":"Mine","source":"you","kind":"text","repo":"Widgets","yours":"Mine"},{"key":"host","value":"devbox","source":"you","kind":"text","yours":"devbox"}],"warnings":[],"files":[".greenlight/config.json"]}"#, exitCode: 0))
            return
        }
        done(RPCResult(stdout: "{}", exitCode: 0))
    }
    // 11b. A host where the scan was never scheduled: Off, and picking an interval schedules it (and installs the timer if missing)
    ud.removeObject(forKey: "greenlightEvery")
    var autoCmds = [String](), scheduled = false, addFails = false, installFails = false, showFails = false
    var holdFirstEdit = false, heldEditDone: ((RPCResult) -> Void)?
    var holdFirstInstall = false, heldInstallDone: ((RPCResult) -> Void)?
    let noSuch = RPCResult(stderrTail: "greenlight: no such automation", exitCode: 1)
    let everyC = Core(session: -9012)
    everyC.executor = CfgExec { cmd, _, _, done in
        autoCmds.append(cmd)
        if holdFirstEdit && cmd.contains("auto.py edit") {
            holdFirstEdit = false; heldEditDone = done; return
        }
        if cmd.contains("auto.py show") && showFails {
            done(RPCResult(stderrTail: "offline", exitCode: 1)); return
        }
        if cmd.contains("auto.py add") {
            if addFails { done(RPCResult(stderrTail: "disk full", exitCode: 1)); return }
            scheduled = true; done(RPCResult(stdout: "{}", exitCode: 0)); return
        }
        if cmd.contains("auto.py install") {
            if holdFirstInstall { holdFirstInstall = false; heldInstallDone = done; return }
            done(installFails ? RPCResult(stderrTail: "no systemd", exitCode: 1) : RPCResult(stdout: "ok", exitCode: 0)); return
        }
        done(scheduled ? RPCResult(stdout: #"{"schedule":"0 3 * * *","enabled":true}"#, exitCode: 0) : noSuch)
    }
    // Uncached first launch defaults to Off (0), stays Off on failed read, and reverts to Off on failed save
    let defaultOff = everyC.greenlightEvery == 0
    showFails = true; addFails = true
    everyC.loadGreenlightEvery()
    let readFailedUncached = spin(until: { !everyC.greenlightEveryLoading && everyC.greenlightEveryFail == .read }) && everyC.greenlightEvery == 0
    everyC.setGreenlightEvery(60)
    let revertToOff = spin(until: { everyC.greenlightEveryFail == .save }) && everyC.greenlightEvery == 0
    // Cached value before confirmed read still reverts to cached value on failed save
    ud.set(30, forKey: "greenlightEvery"); everyC.greenlightEvery = 30
    everyC.setGreenlightEvery(60)
    let unconfirmedRevert = spin(until: { everyC.greenlightEveryFail == .save && everyC.greenlightEvery == 30 })
        && (ud.object(forKey: "greenlightEvery") as? Int) == 30
    showFails = false; addFails = false
    // Fresh host with no automation loads as Off and caches 0; Off doesn't add; Custom (-1) is a no-op
    everyC.loadGreenlightEvery()
    let freshOff = spin(until: { !everyC.greenlightEveryLoading }) && everyC.greenlightEvery == 0 && everyC.greenlightEveryNote.isEmpty
        && (ud.object(forKey: "greenlightEvery") as? Int) == 0
    autoCmds = []; everyC.setGreenlightEvery(0)
    var offDrained = false; DispatchQueue.main.async { offDrained = true }
    let offAdds = spin(until: { offDrained }) && autoCmds.contains { $0.contains("auto.py add") || $0.contains("auto.py install") }
    autoCmds = []; everyC.setGreenlightEvery(-1)
    let customNoop = autoCmds.isEmpty && everyC.greenlightEveryNote.isEmpty
    check("core: uncached first launch defaults Off, fresh host loads Off, skips add on Off, and ignores Custom (-1)",
          defaultOff && readFailedUncached && revertToOff && freshOff && !offAdds && customNoop)
    // Failed add reverts greenlightEvery and keeps ud at 0
    addFails = true; autoCmds = []; everyC.setGreenlightEvery(15)
    let addFailReverts = spin(until: { everyC.greenlightEveryFail == .save })
        && everyC.greenlightEvery == 0 && (ud.object(forKey: "greenlightEvery") as? Int) == 0
    addFails = false
    check("core: failed scan save reverts both before and after a confirmed read",
          unconfirmedRevert && addFailReverts)
    // Rapid 15 -> Off on a fresh host serializes so Off disables the newly added automation
    holdFirstEdit = true; autoCmds = []; everyC.setGreenlightEvery(15); everyC.setGreenlightEvery(0)
    heldEditDone?(noSuch); heldEditDone = nil
    let raceOff = spin(until: {
        autoCmds.last?.hasSuffix("auto.py edit greenlight --disabled") == true
            && (ud.object(forKey: "greenlightEvery") as? Int) == 0
            && everyC.greenlightEveryNote.isEmpty
    }) && everyC.greenlightEvery == 0
        && autoCmds.contains { $0.hasSuffix("auto.py add greenlight --orchestrator --schedule '*/15 * * * *'") }
        && autoCmds.contains { $0.hasSuffix("auto.py install --if-missing") }
    check("core: rapid interval -> Off serializes so add+install never leaves scan enabled", raceOff)
    // Timer install failure persists across queued picks, Off -> on re-checks timer, offline/online read keeps timer warning, and Retry on Custom (-1) runs install only
    scheduled = false; installFails = true; holdFirstInstall = true; autoCmds = []
    everyC.setGreenlightEvery(15); everyC.setGreenlightEvery(30)
    heldInstallDone?(RPCResult(stderrTail: "no systemd", exitCode: 1)); heldInstallDone = nil
    let queuedInstallWarn = spin(until: {
        autoCmds.filter({ $0.hasSuffix("auto.py install --if-missing") }).count == 2
            && everyC.greenlightEveryNote.contains("couldn't start the timer")
    }) && everyC.greenlightTimerFailed && everyC.greenlightEvery == 30 && (ud.object(forKey: "greenlightEvery") as? Int) == 30
    // Switching Off clears the timer warning, and switching back On re-runs install --if-missing (never silently hides a missing timer)
    autoCmds = []; everyC.setGreenlightEvery(0)
    let offClearsTimer = spin(until: { !everyC.greenlightTimerFailed && everyC.greenlightEveryNote.isEmpty && everyC.greenlightEvery == 0 })
    autoCmds = []; everyC.setGreenlightEvery(15)
    let reenableChecksTimer = spin(until: { everyC.greenlightTimerFailed && everyC.greenlightEveryNote.contains("couldn't start the timer") })
        && autoCmds.contains { $0.hasSuffix("auto.py install --if-missing") }
    // Offline read surfaces the read error (Retry calls show, not edit); recovering to Custom (-1) clears the read error and restores the timer warning
    showFails = true; autoCmds = []; everyC.loadGreenlightEvery()
    let offlineShowsRead = spin(until: { !everyC.greenlightEveryLoading && everyC.greenlightEveryFail == .read })
        && everyC.greenlightEveryNote.hasPrefix("Couldn't read") && everyC.greenlightTimerFailed
    showFails = false; autoCmds = []; everyC.retryGreenlightEvery()
    let onlineCustomWarn = spin(until: { !everyC.greenlightEveryLoading && everyC.greenlightEveryFail == nil })
        && everyC.greenlightEvery == -1 && everyC.greenlightTimerFailed
        && everyC.greenlightEveryNote.contains("couldn't start the timer")
        && !autoCmds.contains { $0.contains("auto.py edit") }
    // Retry on a Custom (-1) schedule installs the timer directly without overwriting the schedule via auto.py edit
    installFails = false; autoCmds = []
    everyC.retryGreenlightEvery()
    let retryInstalled = spin(until: { !everyC.greenlightTimerFailed && everyC.greenlightEveryNote.isEmpty })
        && everyC.greenlightEvery == -1
        && autoCmds.contains { $0.hasSuffix("auto.py install --if-missing") }
        && !autoCmds.contains { $0.contains("auto.py edit") }
    check("core: failed timer install survives reload/queued picks/Off->On, offline Retry reads, and timer Retry works on Custom (-1) without edit",
          queuedInstallWarn && offClearsTimer && reenableChecksTimer && offlineShowsRead && onlineCustomWarn && retryInstalled)
    let cronOk = Core.everyMinutes("* * * * *") == 1 && Core.everyMinutes("*/5 * * * *") == 5
        && Core.everyMinutes(" */15  * * * * ") == 15 && Core.everyMinutes("*/60 * * * *") == 60
        && Core.everyMinutes("0 * * * *") == 60 && Core.everyMinutes("*/0 * * * *") == nil
        && Core.everyMinutes("*/45 * * * *") == nil && Core.everyMinutes("*/90 * * * *") == nil
        && Core.everyMinutes("*/+5 * * * *") == nil && Core.everyMinutes("*/5 3 * * *") == nil
        && Core.everyMinutes("*/5-9 * * * *") == nil && Core.everyMinutes("0 3 * * *") == nil
    check("core: everyMinutes accepts only uniform intervals", cronOk)
    let sshHome = FileManager.default.temporaryDirectory.appendingPathComponent("ssh-\(UUID().uuidString)")
    let made = ensureSshConfig(home: sshHome.path)
    let modeOf = { (p: String) in (try? FileManager.default.attributesOfItem(atPath: p))?[.posixPermissions] as? Int }
    let createdBeforeWrite = FileManager.default.fileExists(atPath: made)
        && modeOf(made) == 0o600 && modeOf(sshHome.appendingPathComponent(".ssh").path) == 0o700
    try? "Host box\n".write(toFile: made, atomically: false, encoding: .utf8)
    let preserved = ensureSshConfig(home: sshHome.path) == made && (try? String(contentsOfFile: made, encoding: .utf8)) == "Host box\n"
    try? FileManager.default.removeItem(at: sshHome)
    let linkHome = FileManager.default.temporaryDirectory.appendingPathComponent("ssh-link-\(UUID().uuidString)")
    let linkDir = linkHome.appendingPathComponent(".ssh")
    let linkTarget = linkHome.appendingPathComponent("missing-target")
    try? FileManager.default.createDirectory(at: linkDir, withIntermediateDirectories: true)
    try? FileManager.default.createSymbolicLink(atPath: linkDir.appendingPathComponent("config").path, withDestinationPath: linkTarget.path)
    _ = ensureSshConfig(home: linkHome.path)
    let danglingUntouched = !FileManager.default.fileExists(atPath: linkTarget.path)
        && (try? FileManager.default.destinationOfSymbolicLink(atPath: linkDir.appendingPathComponent("config").path)) == linkTarget.path
    try? FileManager.default.removeItem(at: linkHome)
    check("hosts: Edit ~/.ssh/config creates a missing file atomically (0600/0700), leaves existing files, and never follows dangling symlinks",
          createdBeforeWrite && preserved && danglingUntouched)
    // sshHosts keeps git-prefixed dev hosts while filtering code-hosting forge entries case-insensitively
    do {
        invalidateSshHostsCache()
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ssh-forge-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir); invalidateSshHostsCache() }
        let cfg = dir.appendingPathComponent("config")
        let forgeOpts = dir.appendingPathComponent("forge-opts")
        try? "HostName github.com\nUser git\n".write(to: forgeOpts, atomically: true, encoding: .utf8)
        let scopedLeak = dir.appendingPathComponent("scoped-leak")
        try? "Host leak-forge\n  User dev\n".write(to: scopedLeak, atomically: true, encoding: .utf8)
        let sample = """
        Host devbox
          HostName 10.0.0.2
        Match host devbox
          User git
        Host git gitbox git-dev git-runner gitea
          HostName 10.0.0.10
          User dev
        Host github.com
          IdentityFile ~/.ssh/id_gh
        Host GitHub.com
          IdentityFile ~/.ssh/id_gh_cap
        Host ssh.github.com
          Port 443
        Host gitlab.com
        Host GitLab.com
        Host bitbucket.org
        Host Bitbucket.org
        Host codeberg.org
        Host work-gh
          HostName github.com
          User git
        Host work-gl
          HostName altssh.gitlab.com
        Host included-gh
          Include forge-opts
        Host included-gh-2
          Include forge-opts
        Host other
          Include scoped-leak
        Host leak-forge
          User git
        Host corp-forge
          HostName gitlab.corp.example
          User git
        Host selfhosted-gitlab
          HostName gitlab.corp.example
          User admin
        Host first-wins
          User dev
        Host first-wins
          User git
        Host neg-box !neg-*
          User git
        Host neg-box
          User dev
        Host box1 !box[0-9]
          User dev
        Host *
          User git
        """
        try? sample.write(to: cfg, atomically: true, encoding: .utf8)
        let got = sshHosts(configPath: cfg.path)
        let want = ["devbox", "git", "gitbox", "git-dev", "git-runner", "gitea", "other", "selfhosted-gitlab", "first-wins", "neg-box", "box1"]
        check("hosts: sshHosts keeps git-prefixed dev hosts while filtering forge domains, HostName forges, User git, conditional Includes, Match, and first-wins/negation: got=\(got)", got == want)
        // Diamond Include DAG (16 levels x 2 includes = 2^16 paths) completes swiftly without exponential traversal
        let dagDir = dir.appendingPathComponent("dag")
        try? FileManager.default.createDirectory(at: dagDir, withIntermediateDirectories: true)
        for i in 0..<15 {
            let next = dagDir.appendingPathComponent("l\(i + 1)").path
            try? "Include \(next)\nInclude \(next)\n".write(to: dagDir.appendingPathComponent("l\(i)"), atomically: true, encoding: .utf8)
        }
        try? "Host dag-leaf\n  User dev\n".write(to: dagDir.appendingPathComponent("l15"), atomically: true, encoding: .utf8)
        let tDag = Date()
        let dagHosts = sshHosts(configPath: dagDir.appendingPathComponent("l0").path)
        check("hosts: sshHosts bounds repeated diamond Include traversal without hanging: \(dagHosts) in \(Date().timeIntervalSince(tDag))s",
              dagHosts == ["dag-leaf"] && Date().timeIntervalSince(tDag) < 2)
    }
    // Notifications: helper + real Settings › Autonomy SwiftUI view (.onAppear & didBecomeActiveNotification)
    do {
        struct AutonomyHost: View {
            @ObservedObject var c: Core
            var body: some View { VStack(alignment: .leading) { SettingsView(c: c).autonomyPane }.frame(width: 640) }
        }
        NSApp.finishLaunching()
        let autAx = AXUIElementCreateApplication(getpid())
        let autEnh = "AXEnhancedUserInterface" as CFString
        AXUIElementSetAttributeValue(autAx, autEnh, kCFBooleanTrue)
        defer { AXUIElementSetAttributeValue(autAx, autEnh, kCFBooleanFalse) }
        var notifState: (UNAuthorizationStatus, UNAlertStyle) = (.denied, .banner), bannerReads = 0
        everyC.bannersOff = false
        everyC.readNotificationSettings = { done in bannerReads += 1; done(notifState.0, notifState.1) }
        func hasBannerButton(_ node: AnyObject) -> Bool {
            if let b = node as? NSButton, b.title == "Open System Settings" { return true }
            if node.accessibilityRole?() == .button,
               node.accessibilityTitle?() == "Open System Settings" || node.accessibilityLabel?() == "Open System Settings" { return true }
            if let v = node as? NSView, v.subviews.contains(where: { hasBannerButton($0) }) { return true }
            return ((node.accessibilityChildren?() as? [AnyObject]) ?? []).contains(where: { hasBannerButton($0) })
        }
        let autHost = NSHostingView(rootView: AutonomyHost(c: everyC))
        let autWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 680, height: 640), styleMask: [.titled], backing: .buffered, defer: false)
        autWin.contentView = autHost
        autWin.orderBack(nil)
        defer { autWin.orderOut(nil) }
        autHost.layoutSubtreeIfNeeded()
        let shownOnAppear = spin(until: {
            autHost.layoutSubtreeIfNeeded()
            return bannerReads >= 1 && everyC.bannersOff && hasBannerButton(autHost)
        })
        notifState = (.authorized, .banner)
        let beforeActive = bannerReads
        NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: NSApp)
        let clearedOnActive = spin(until: {
            autHost.layoutSubtreeIfNeeded()
            return bannerReads > beforeActive && !everyC.bannersOff && !hasBannerButton(autHost)
        })
        check("notifications: Settings › Autonomy reads banner status on appear and activation, and shows the System Settings button when blocked",
              Core.bannersBlocked(.denied, .banner) && Core.bannersBlocked(.authorized, .none)
              && !Core.bannersBlocked(.authorized, .banner) && !Core.bannersBlocked(.notDetermined, .none)
              && shownOnAppear && clearedOnActive)
        let copyValueSel = NSSelectorFromString("accessibilityValue")
        func allText(_ node: AnyObject) -> [String] {
            var out: [String] = []
            if let st = node as? NSAccessibilityStaticText, let v = st.accessibilityValue(), !v.isEmpty {
                out.append(v)
            } else if let obj = node as? NSObject, obj.responds(to: copyValueSel),
                      let v = obj.perform(copyValueSel)?.takeUnretainedValue() as? String, !v.isEmpty {
                out.append(v)
            }
            if let l = node.accessibilityLabel?(), !l.isEmpty { out.append(l) }
            if let t = node.accessibilityTitle?(), !t.isEmpty { out.append(t) }
            for ch in (node.accessibilityChildren?() as? [AnyObject]) ?? [] { out += allText(ch) }
            return out
        }
        let autCopyOK = spin(until: {
            autHost.layoutSubtreeIfNeeded()
            let t = allText(autHost).joined(separator: "\n")
            return t.contains("counted in the round summary") && !t.contains("round banner")
                && t.contains("in Center's chat.") && !t.contains("as one notification")
        })
        struct AutoRunHost: View {
            @ObservedObject var c: Core
            var body: some View { VStack(alignment: .leading) { SettingsView(c: c).autoRun }.frame(width: 640) }
        }
        let arHost = NSHostingView(rootView: AutoRunHost(c: everyC))
        let arWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 680, height: 320), styleMask: [.titled], backing: .buffered, defer: false)
        arWin.contentView = arHost
        arWin.orderBack(nil)
        defer { arWin.orderOut(nil) }
        let arCopyOK = spin(until: {
            arHost.layoutSubtreeIfNeeded()
            let t = allText(arHost).joined(separator: "\n")
            return t.contains("only if it needs you") && !t.contains("finishes or needs you")
        })
        check("notifications: Settings copy matches silent-news behavior (no round banner, brief notification, or auto-run finished claims)",
              autCopyOK && arCopyOK)
    }
    try? FileManager.default.removeItem(at: everyC.transcriptFile); try? FileManager.default.removeItem(at: everyC.questionsURL)

    let rsCfg = RulesStore(executor: cfgExec)
    rsCfg.targetHost = "devbox.example"
    rsCfg.mirrorLocal = false
    rsCfg.pick("widgets")
    let staleGet = pendingCfgDone
    rsCfg.cfgDraft["name"] = "Typed While Saving"
    rsCfg.setConfig("name", "Mine", raw: true)
    let keptNewerDraft = rsCfg.cfgDraft["name"] == "Typed While Saving" && rsCfg.cfgKeys.first(where: { $0.key == "name" })?.value == "Mine"
    // Stale repo-config-get landing after setConfig must NOT clobber newer cfgKeys
    staleGet?(RPCResult(stdout: #"{"keys":[{"key":"name","value":"Stale","source":"repo","kind":"text"}],"warnings":[],"files":[]}"#, exitCode: 0))
    let seqGuarded = rsCfg.cfgKeys.first(where: { $0.key == "name" })?.value == "Mine"
    rsCfg.setConfig("appearance.theme", "pink", raw: true)
    let errShown = rsCfg.status.contains("expected one of")
    rsCfg.setConfig("host", nil)
    let dropMsg = rsCfg.status == "Dropped your host override."
    rsCfg.setConfig("name", nil)
    let resetMsg = rsCfg.status == "Reset name to the repo's."
    rsCfg.setConfig("shared", nil)
    let sharedMsg = rsCfg.status == "Dropped this repo's shared override; a shared override still applies."
    // Typing a replacement while a reset RPC is in flight must not be wiped when the reset completes
    deferReset = true
    rsCfg.cfgDraft["name"] = "Old Draft"
    rsCfg.setConfig("name", nil)
    rsCfg.cfgDraft["name"] = "Replacement Typed During Reset"
    pendingResetDone?(RPCResult(stdout: #"{"keys":[{"key":"name","value":"Widgets","source":"repo","kind":"text","repo":"Widgets"}],"warnings":[],"files":[".greenlight/config.json"]}"#, exitCode: 0))
    let keptResetDraft = rsCfg.cfgDraft["name"] == "Replacement Typed During Reset"
    deferReset = false
    // Remote host local mirror failure surfaces in status
    rsCfg.mirrorLocal = true
    rsCfg.setConfig("name", "Mine", raw: true)
    let mirrorWarn = rsCfg.status.contains("Local mirror failed: disk full")
    check("repo-config: local copy includes server identity and edit", mirrorWrites.count == 1 &&
          mirrorWrites[0]["identity"] as? String == "github.com/acme/widgets" && mirrorWrites[0]["value"] as? String == "Mine")
    rsCfg.setConfig("host", nil)
    check("repo-config: reset carries the same identity", mirrorWrites.count == 2 &&
          mirrorWrites[1]["identity"] as? String == "github.com/acme/widgets" && mirrorWrites[1]["reset"] as? Bool == true)
    rsCfg.setConfig("name", nil)
    check("repo-config: missing server identity skips reset", mirrorWrites.count == 2 && rsCfg.status.contains("Local mirror skipped"))
    rsCfg.setConfig("shared", nil)
    check("repo-config: empty server identity skips reset", mirrorWrites.count == 2 && rsCfg.status.contains("shared override still applies. Local mirror skipped"))
    // A repo this host can't show the config of: its reason belongs to the Config tab, not to the status every tab shows
    rsCfg.pick("widgets")
    pendingCfgDone?(RPCResult(stdout: #"{"error":"widgets: no checkout of it on this host"}"#, exitCode: 0))
    let cfgErrKept = rsCfg.cfgError.contains("no checkout") && rsCfg.status == "" && rsCfg.cfgKeys.isEmpty
    rsCfg.setHost("mac")  // fails: said beside the refusal, never instead of it or hidden by it
    let bothShown = rsCfg.cfgStatus == "host-set refused" && rsCfg.cfgError.contains("no checkout")
    rsCfg.status = rsCfg.cfgError  // the host is offline: every call gives the one reason
    check("repo-config: a refusal and another setting's error both show, the same reason only once", bothShown && rsCfg.cfgStatus == "")
    let olderCfgDone = pendingCfgDone  // answered already: its refusal again stands for one that lands late
    rsCfg.pick("widgets")
    pendingCfgDone?(RPCResult(stdout: #"{"keys":[{"key":"name","value":"Fresh","source":"repo","kind":"text"}],"warnings":[],"files":[]}"#, exitCode: 0))
    olderCfgDone?(RPCResult(stdout: #"{"error":"widgets: late"}"#, exitCode: 0))
    check("repo-config: a config the host can't show says why in its own tab only, never over a newer answer",
          cfgErrKept && rsCfg.cfgError == "" && rsCfg.cfgKeys.first?.value == "Fresh")
    rsCfg.pick("widgets")
    let widgetsDone = pendingCfgDone
    rsCfg.pick("gadgets")
    widgetsDone?(RPCResult(stdout: #"{"error":"widgets: late"}"#, exitCode: 0))
    check("repo-config: a late refusal never shows for another repo", rsCfg.cfgError == "")
    rsCfg.pick("widgets")
    check("repo-config: RulesStore setConfig guards order, preserves newer drafts, surfaces errors & mirror failures",
          keptNewerDraft && seqGuarded && errShown && dropMsg && resetMsg && sharedMsg && keptResetDraft && mirrorWarn)

    // 11c. A save goes only where its text was loaded from: a load that failed or is still on its way saves nothing
    var down = false, wrote = [String](), late = [(RPCResult) -> Void]()
    let safeExec = CfgExec { cmd, _, _, done in
        let op = cmd.components(separatedBy: "task '").last?.components(separatedBy: "'").first ?? ""
        if ["lifecycle-set", "prompt-set", "prompt-agent-set", "instructions-set", "memory-set", "autorun-set"].contains(op) { wrote.append(cmd) }
        if down { done(RPCResult(stdout: #"{"error":"host is down"}"#, exitCode: 0)); return }
        let answers = [
            "lifecycle-get": #"{"stages":[{"key":"ci","req":"ci"}],"options":{"solo":""},"rules":"Widgets only","source":"yours","builtins":{"ci":"CI"}}"#,
            "prompt-get": #"{"kind":"review","text":"Mine","default":"Def","own":true,"vars":["mr"]}"#,
            "autorun-get": #"{"on":{"ci":0},"kinds":[{"kind":"ci","when":"fail","gates":["a"]}]}"#,
            "instructions-get": #"{"text":"Be brief"}"#,
            "instructions-set": #"{"text":"Be brief"}"#,
            "memory-list": #"{"notes":[{"name":"n1","text":"hello"}]}"#,
            "memory-set": #"{"notes":[{"name":"n1","text":"hello"},{"name":"n2","text":"new"}]}"#,
        ]
        let answer = RPCResult(stdout: answers[op] ?? "{}", exitCode: 0)
        if op.hasSuffix("-get") && cmd.contains("gadgets") { late.append { _ in done(answer) } } else { done(answer) }
    }
    let keyed = RulesStore(executor: CfgExec { _, _, _, _ in })
    keyed.repo = "widgets"
    keyed.got(["stages": [["key": "stage2", "done": "signoff"], ["key": "merge"]], "builtins": ["merge": "Merged", "ci_green": "CI passes"]])
    keyed.addOwnStage()
    let freeKey = keyed.stages.map(\.key) == ["stage2", "stage3", "merge"] && keyed.stages.map(\.own) == [true, true, false]
    keyed.stages.remove(at: 0); keyed.addOwnStage()
    let gapKey = Set(keyed.stages.map(\.key)).count == 3
    keyed.stages[0].key = "merge"
    keyed.save()
    check("settings: a new stage gets a key no other has, and stays yours while its key reads like a built-in's",
          freeKey && gapKey && keyed.stages[0].own && keyed.status.contains("built-in stage"))
    let safe = RulesStore(executor: safeExec)
    safe.targetHost = "devbox.example"
    down = true; safe.loadInstructions(); safe.loadNotes()
    safe.saveInstructions()
    safe.newNote(); safe.note = "n1"; safe.saveNote()
    check("settings: instructions and notes that didn't load say why, and can't be saved over what's on the host",
          wrote.isEmpty && !safe.instructionsLoaded && safe.instructionsError == "host is down" && safe.notesError == "host is down")
    down = false; safe.loadInstructions(); safe.loadNotes()
    let keptTyping = safe.noteNew && safe.note == "n1" && !safe.noteText.isEmpty
    safe.saveNote(); let refused = wrote.isEmpty && safe.status.contains("already exists")
    safe.note = "N1"; let caseToo = safe.noteTaken
    safe.note = "n2"; safe.saveNote()
    let savedNew = wrote.count == 1 && !safe.noteNew && safe.note == "n2"
    safe.openNote((name: "n1", text: "hello")); safe.saveNote()
    safe.saveInstructions()
    check("settings: a new note never replaces one with its name; a note you opened, and instructions that loaded, save",
          keptTyping && refused && caseToo && savedNew && wrote.count == 3 && safe.instructionsError == "")
    wrote = []; safe.pick("widgets")
    let shown = safe.rules == "Widgets only" && safe.reviewOwn && safe.lifecycleLoaded && safe.promptLoaded
    safe.pick("gadgets")
    let blank = safe.rules == "" && safe.stages.isEmpty && safe.options.isEmpty && safe.review == "" && safe.autoOn.isEmpty && safe.autoKinds.isEmpty
    safe.save(); safe.saveReview()
    check("settings: another repo's page never shows or saves the last one's while it loads", shown && blank && wrote.isEmpty)
    let answer = RPCResult(stdout: "", exitCode: 0)
    late.forEach { $0(answer) }
    safe.save()
    check("settings: once it's loaded, it saves", safe.lifecycleLoaded && wrote.count == 1 && wrote[0].contains("gadgets"))
    // Edits: another repo, prompt or note asks before it drops them
    var asked = [String](), yes = false
    let itsHost = safe.targetHost
    safe.askDrop = { asked.append($0); return yes }
    safe.open("widgets")
    let clean = safe.repo == "widgets" && asked.isEmpty && safe.repoEdits.isEmpty
    safe.rules = "Typed"; safe.review = "Mine too"
    safe.open("gizmos"); safe.pickKind("ci"); safe.open("widgets")
    let stayed = safe.repo == "widgets" && safe.kind == "review" && safe.rules == "Typed" && safe.review == "Mine too"
        && asked == ["lifecycle and rules, prompt of widgets", "prompt of widgets"]
    yes = true; safe.open("gizmos")
    check("settings: a repo or prompt switch asks before it drops edits, and Cancel keeps both; no edits, no question",
          clean && stayed && safe.repo == "gizmos" && safe.repoEdits.isEmpty && safe.rules == "Widgets only")
    // A save's answer comes a moment later: what was typed meanwhile stays, still to be saved, and a switch that wasn't saved goes back
    var held = [() -> Void](), refuse = false
    let slow = RulesStore(executor: CfgExec { cmd, _, _, done in
        let op = cmd.components(separatedBy: "task '").last?.components(separatedBy: "'").first ?? ""
        let answers = [
            "lifecycle-get": #"{"stages":[{"key":"ci","req":"ci"}],"options":{"solo":""},"rules":"Old","source":"yours","builtins":{"ci":"CI"}}"#,
            "lifecycle-set": #"{"stages":[{"key":"ci","req":"ci"}],"options":{"solo":""},"rules":"Sent","source":"yours","builtins":{"ci":"CI"}}"#,
            "prompt-get": #"{"kind":"review","text":"Old","default":"Def","own":true,"vars":["mr"]}"#,
            "prompt-set": #"{"kind":"review","text":"Sent","default":"Def","own":true,"vars":["mr"]}"#,
            "autorun-get": #"{"on":{},"kinds":[{"kind":"ci","when":"fail","gates":["a"]}]}"#,
            "instructions-get": #"{"text":"Old"}"#, "instructions-set": #"{"text":"Sent"}"#,
        ]
        let answer = RPCResult(stdout: refuse ? #"{"error":"host is down"}"# : answers[op] ?? "{}", exitCode: 0)
        if op.hasSuffix("-set") && op != "prompt-agent-set" { held.append { done(answer) } } else { done(answer) }
    })
    slow.targetHost = "devbox.example"
    slow.loadInstructions(); slow.pick("widgets")
    func saveAll(typing: String?) {
        slow.instructions = "Sent"; slow.rules = "Sent"; slow.review = "Sent"
        slow.saveInstructions(); slow.save(); slow.saveReview()
        if let typing { slow.instructions = typing; slow.rules = typing; slow.review = typing }
        let answers = held; held = []; answers.forEach { $0() }
    }
    saveAll(typing: "Sent, and more")
    check("settings: what you type while a save runs stays, and still counts as unsaved",
          slow.instructions == "Sent, and more" && slow.rules == "Sent, and more" && slow.review == "Sent, and more"
              && slow.instructionsEdited && slow.repoEdits == ["lifecycle and rules", "prompt"])
    saveAll(typing: nil)
    check("settings: a save with nothing typed since leaves nothing unsaved", !slow.instructionsEdited && slow.repoEdits.isEmpty && slow.rules == "Sent")
    refuse = true; slow.setAuto("ci", 0)
    let flipped = slow.autoOn["ci"] == 0
    held.forEach { $0() }
    check("settings: an auto-run switch that couldn't be saved goes back to off and says why", flipped && slow.autoOn.isEmpty && slow.status == "host is down")
    asked = []; yes = false
    safe.openNote((name: "n2", text: "new")); safe.noteText = "typed"
    safe.newNote(); safe.openNote((name: "n1", text: "hello")); safe.openNote((name: "n2", text: "new")); safe.loadNotes()
    let noteStayed = safe.note == "n2" && safe.noteText == "typed" && asked == ["note n2", "note n2"]
    safe.saveNote(); safe.openNote((name: "n1", text: "hello"))
    check("settings: so does another note; saved, it doesn't", noteStayed && safe.note == "n1" && asked.count == 2)
    safe.targetHost = host; safe.instructions = "Typed too"; safe.closed()
    let back = RulesStore.reopened(); back.loadInstructions()
    let keptIt = back === safe && back.instructions == "Typed too"
    back.saveInstructions(); back.closed()
    check("settings: closed with edits, it opens with them again; saved, it starts over", keptIt && !back.instructionsEdited && RulesStore.reopened() !== safe)
    safe.targetHost = itsHost; safe.askDrop = { _ in true }; safe.pick("gadgets")  // as it was
    down = true; safe.pick("gizmos"); wrote = []; safe.save(); safe.saveReview()
    let whyShown = safe.repoError == "host is down" && safe.repoUnloaded && wrote.isEmpty
    down = false; safe.retryRepo()
    check("settings: a repo that didn't load says why, and Retry loads it", whyShown && !safe.repoUnloaded && safe.repoError == "" && safe.rules == "Widgets only")
    // Reopening the already-selected repo skips redundant GETs so edits typed right after aren't overwritten,
    // while prompt-kind switches and failed-load retries still run.
    do {
        var failOps = Set<String>(), gets = [String](), delayed = [() -> Void](), reopenAsked = [String](), allowDrop = false
        let flush: () -> Void = { let q = delayed; delayed = []; q.forEach { $0() } }
        let reopenExec = CfgExec { cmd, _, _, done in
            let op = cmd.components(separatedBy: "task '").last?.components(separatedBy: "'").first ?? ""
            if op.hasSuffix("-get") { gets.append(op) }
            let isCiPrompt = cmd.contains("/ci'")
            let answers = [
                "lifecycle-get": #"{"stages":[{"key":"ci","req":"ci"}],"options":{"solo":""},"rules":"Old","source":"yours","builtins":{"ci":"CI"}}"#,
                "prompt-get": isCiPrompt
                    ? #"{"kind":"ci","text":"CI prompt","default":"Def","own":true,"vars":["mr"]}"#
                    : #"{"kind":"review","text":"Old","default":"Def","own":true,"vars":["mr"]}"#,
                "autorun-get": #"{"on":{"ci":0},"kinds":[{"kind":"ci","when":"fail","gates":["a"]}]}"#,
                "repo-config-get": #"{"keys":[{"key":"name","value":"Widgets","source":"repo","kind":"text"}],"warnings":[],"files":[".greenlight/config.json"]}"#,
            ]
            let answer = RPCResult(stdout: failOps.contains(op) ? #"{"error":"host is down"}"# : answers[op] ?? "{}", exitCode: 0)
            if op.hasSuffix("-get") { delayed.append { done(answer) } } else { done(answer) }
        }
        let reopen = RulesStore(executor: reopenExec)
        reopen.targetHost = "devbox.example"
        reopen.askDrop = { reopenAsked.append($0); return allowDrop }
        reopen.open("widgets"); flush()
        gets = []
        reopen.open("widgets")  // already selected & clean: must not re-fetch
        reopen.rules = "Draft rules"; reopen.review = "Draft prompt"; reopen.cfgDraft["name"] = "Draft cfg"
        flush()
        let keptAfterReopen = gets.isEmpty && reopen.rules == "Draft rules" && reopen.review == "Draft prompt"
            && reopen.cfgDraft["name"] == "Draft cfg"
            && reopen.lifecycleEdited && reopen.promptEdited && reopen.repoEdits == ["lifecycle and rules", "prompt", "config"]
        check("settings: reopening the selected clean repo skips redundant reloads and keeps edits typed after the click", keptAfterReopen)

        // Same-repo prompt-kind switch still loads only the new prompt and preserves Rules edits
        reopen.review = "Old"; reopen.cfgDraft = [:]  // leave only Rules edited
        gets = []; reopenAsked = []
        reopen.open("widgets", kind: "ci")
        let onlyPromptFetched = gets == ["prompt-get"] && reopen.kind == "ci" && !reopen.promptLoaded && reopenAsked.isEmpty
        flush()
        let switchedKindKeptRules = onlyPromptFetched && reopen.promptLoaded && reopen.review == "CI prompt"
            && reopen.rules == "Draft rules" && reopen.lifecycleEdited
        // Prompt edits still guard a prompt-kind switch on the same repo
        reopen.review = "Dirty CI"; gets = []; reopenAsked = []; allowDrop = false
        reopen.open("widgets", kind: "review")
        let guardedKindSwitch = gets.isEmpty && reopen.kind == "ci" && reopen.review == "Dirty CI" && reopenAsked == ["prompt of widgets"]
        check("settings: same-repo prompt-kind change loads only the prompt while keeping Rules edits and prompt dirty checks",
              switchedKindKeptRules && guardedKindSwitch)

        // Clicking the same repo while its initial load is still in flight does not fire duplicate GETs
        allowDrop = true; gets = []
        reopen.open("gadgets")
        let initialCount = gets.count
        reopen.open("gadgets")
        let noDupInFlight = initialCount == 4 && gets.count == 4
        flush()
        check("settings: reopening a repo while its load is in flight does not fire duplicate GETs",
              noDupInFlight && reopen.repo == "gadgets" && !reopen.repoUnloaded && reopen.rules == "Old")

        // Full failed-load retry via reopening the same repo
        failOps = ["lifecycle-get", "prompt-get", "autorun-get", "repo-config-get"]
        reopen.open("gizmos", kind: "review"); flush()
        let fullFailed = reopen.repoUnloaded && reopen.repoError == "host is down" && reopen.cfgError == "host is down"
        failOps = []; gets = []
        reopen.open("gizmos"); flush()
        let fullRetried = fullFailed && Set(gets) == Set(["lifecycle-get", "prompt-get", "autorun-get", "repo-config-get"])
            && !reopen.repoUnloaded && reopen.repoError == "" && reopen.cfgError == ""
            && reopen.rules == "Old" && reopen.review == "Old" && reopen.cfgKeys.first?.value == "Widgets"

        // Partial failed-load retry via reopening the same repo retries only what failed and keeps edits in loaded parts
        failOps = ["prompt-get"]
        reopen.open("sprockets"); flush()
        let partialFailed = reopen.lifecycleLoaded && !reopen.promptLoaded && reopen.repoUnloaded && reopen.repoError == "host is down"
        reopen.rules = "Edited before retry"
        failOps = []; gets = []
        reopen.open("sprockets")
        let onlyPromptRetried = gets == ["prompt-get"]
        reopen.rules = "Edited during retry"
        flush()
        let partialRetried = partialFailed && onlyPromptRetried && !reopen.repoUnloaded && reopen.repoError == ""
            && reopen.promptLoaded && reopen.rules == "Edited during retry" && reopen.lifecycleEdited

        // Config-only failed-load retry via reopening the same repo retries only repo-config-get
        failOps = ["repo-config-get"]
        reopen.open("cogs"); flush()
        let cfgFailed = !reopen.repoUnloaded && reopen.cfgError == "host is down" && reopen.cfgKeys.isEmpty
        failOps = []; gets = []
        reopen.open("cogs")
        let onlyCfgRetried = gets == ["repo-config-get"]
        flush()
        let cfgRetried = cfgFailed && onlyCfgRetried && reopen.cfgError == "" && reopen.cfgKeys.first?.value == "Widgets"
        check("settings: reopening a repo after a failed or partial load retries only what failed without clobbering edits",
              fullRetried && partialRetried && cfgRetried)
    }
    // Replies out of order: each request is held, and answered by hand with its own text.
    do {
        var asks = [(op: String, arg: String, done: (String) -> Void)]()
        let store = RulesStore(executor: CfgExec { cmd, _, _, done in
            let parts = cmd.components(separatedBy: "task '").last?.components(separatedBy: "'") ?? []
            asks.append((op: parts.first ?? "", arg: parts.count > 2 ? parts[2] : "", done: { done(RPCResult(stdout: $0, exitCode: 0)) }))
        })
        store.targetHost = "devbox.example"
        store.askDrop = { _ in true }
        func body(_ op: String, _ arg: String, _ text: String) -> String {
            if op.hasPrefix("lifecycle") {
                return #"{"stages":[{"key":"ci","req":"ci"}],"options":{},"rules":"\#(text)","source":"yours","builtins":{"ci":"CI"}}"#
            }
            if op.hasPrefix("autorun") { return #"{"on":{"\#(text)":0},"kinds":[]}"# }
            if op.hasPrefix("prompt") {
                return #"{"kind":"\#(arg.components(separatedBy: "/").last ?? "")","text":"\#(text)","default":"Def","own":true,"vars":[]}"#
            }
            return #"{"keys":[{"key":"name","value":"Widgets","source":"repo","kind":"text"}],"warnings":[],"files":[]}"#
        }
        /// Answer the oldest held request for op (and arg); false: there's none.
        func reply(_ op: String, _ arg: String, _ text: String, fails: Bool = false) -> Bool {
            guard let i = asks.firstIndex(where: { $0.op == op && $0.arg == arg }) else { return false }
            asks.remove(at: i).done(fails ? #"{"error":"\#(text)"}"# : body(op, arg, text)); return true
        }
        func replyAll(_ text: String) { while let a = asks.first { _ = reply(a.op, a.arg, text) } }

        // widgets → gadgets → widgets: the first visit's replies come late, some before the second's and some after
        store.open("widgets"); store.open("gadgets"); store.open("widgets")
        var sent = reply("lifecycle-get", "widgets", "stale") && reply("prompt-get", "widgets/review", "stale", fails: true)
        let early = sent && !store.lifecycleLoaded && store.repoError.isEmpty && store.rules.isEmpty
        store.open("widgets")  // the second visit's requests are still out: nothing to ask again
        let noneTwice = asks.filter { $0.op == "lifecycle-get" && $0.arg == "widgets" }.count == 1
            && asks.filter { $0.op == "prompt-get" && $0.arg == "widgets/review" }.count == 1
        let oldAuto = asks.firstIndex { $0.op == "autorun-get" && $0.arg == "widgets" }.map { asks.remove(at: $0) }
        sent = reply("autorun-get", "widgets", "fresh")
        oldAuto?.done(body("autorun-get", "widgets", "stale"))
        replyAll("fresh")
        check("settings: replies from an earlier visit to a repo are ignored, before and after this visit's",
              early && noneTwice && sent && oldAuto != nil && Set(store.autoOn.keys) == ["fresh"]
                  && store.rules == "fresh" && store.review == "fresh" && store.repoError.isEmpty && store.repoEdits.isEmpty)
        store.open("widgets")
        check("settings: a repo with no auto-run jobs counts as loaded, and isn't asked for again", store.autoKinds.isEmpty && asks.isEmpty)

        /// Answers every request for op and arg but the newest with older text; false: there was no newer one.
        func dropOlder(_ op: String, _ arg: String) -> Bool {
            let n = asks.filter { $0.op == op && $0.arg == arg }.count
            for _ in 1 ..< max(n, 1) { _ = reply(op, arg, "stale") }
            return n > 1
        }
        // Saved, left and come back to: the save's reply lands on a blank page, which nobody typed. It's loaded again, now that it's saved
        store.rules = "Mine"; store.save()
        store.open("gadgets"); store.open("widgets")
        sent = reply("lifecycle-set", "widgets", "Mine")
        let blank = sent && !store.lifecycleLoaded && !store.lifecycleEdited
        sent = dropOlder("lifecycle-get", "widgets") && !store.lifecycleLoaded && reply("lifecycle-get", "widgets", "Mine")
        check("settings: a save answered after you left the repo and came back shows what was saved, never a blank page as your edit",
              blank && sent && store.rules == "Mine" && store.stages.count == 1 && !store.lifecycleEdited)
        replyAll("Mine"); store.rules = "Mine"

        store.review = "My prompt"; store.saveReview()
        sent = reply("prompt-agent-set", "widgets/review", "")
        store.pickKind("ci"); store.pickKind("review")
        sent = reply("prompt-set", "widgets/review", "My prompt") && sent
        let promptBlank = sent && !store.promptLoaded && !store.promptEdited
        sent = dropOlder("prompt-get", "widgets/review") && !store.promptLoaded && reply("prompt-get", "widgets/review", "My prompt")
        check("settings: so does a prompt's save after you switched prompts and back",
              promptBlank && sent && store.review == "My prompt" && store.reviewOwn && !store.promptEdited)
        replyAll("My prompt"); store.review = "My prompt"

        // The same trips, but this visit's load read the host before the save did, and is answered first: its older text isn't yours
        store.rules = "New"; store.save()
        store.open("gadgets"); store.open("widgets")
        sent = reply("lifecycle-get", "widgets", "Mine") && reply("lifecycle-set", "widgets", "New")
        check("settings: a reload's older rules, answered before the save, don't replace the saved ones", sent && store.rules == "New" && !store.lifecycleEdited)
        replyAll("New")
        store.review = "New"; store.saveReview()
        sent = reply("prompt-agent-set", "widgets/review", "")
        store.pickKind("ci"); store.pickKind("review")
        sent = reply("prompt-get", "widgets/review", "My prompt") && reply("prompt-set", "widgets/review", "New") && sent
        check("settings: nor does a reload's older prompt", sent && store.review == "New" && !store.promptEdited)
        replyAll("New")

        store.rules = "Sent"; store.save()
        store.open("gadgets"); store.open("widgets")
        sent = reply("lifecycle-get", "widgets", "New")
        store.rules = "New, typed after"
        sent = reply("lifecycle-set", "widgets", "Sent") && sent
        check("settings: text typed on the reloaded page outlives the earlier save's reply", sent && store.rules == "New, typed after" && store.lifecycleEdited)
        replyAll("Sent"); store.rules = "Sent"
        store.review = "Sent"; store.saveReview()
        sent = reply("prompt-agent-set", "widgets/review", "")
        store.pickKind("ci"); store.pickKind("review")
        sent = reply("prompt-get", "widgets/review", "New") && sent
        store.review = "New, typed after"
        sent = reply("prompt-set", "widgets/review", "Sent") && sent
        check("settings: and so does a prompt typed on its reloaded page", sent && store.review == "New, typed after" && store.promptEdited)
        replyAll("Sent"); store.review = "Sent"

        // A save or Use default answered after you came back, and the host picked before you left, or since: neither brings back the last one
        func answer(_ op: String, host mode: String) -> Bool {
            guard let i = asks.firstIndex(where: { $0.op == op && $0.arg == "widgets" }) else { return false }
            asks.remove(at: i).done(#"{"stages":[{"key":"ci","req":"ci"}],"options":{"host":"\#(mode)"},"host_info":{"mode":"\#(mode)"},"mode":"\#(mode)","rules":"Sent","source":"yours","builtins":{"ci":"CI"}}"#)
            return true
        }
        func shows(_ mode: String) -> Bool { store.options["host"] == mode && store.repoHostMode == mode }
        for op in ["lifecycle-set", "lifecycle-reset"] {
            if op == "lifecycle-set" { store.save() } else { store.reset() }
            store.setHost("auto"); sent = answer("host-set", host: "auto")
            store.open("gadgets"); store.open("widgets")
            sent = answer(op, host: "mac") && dropOlder("lifecycle-get", "widgets") && answer("lifecycle-get", host: "auto") && sent
            check("settings: \(op) answered after you came back keeps the host picked before you left",
                  sent && store.lifecycleLoaded && shows("auto") && !store.lifecycleEdited && !store.status.isEmpty)
            replyAll("Sent")

            if op == "lifecycle-set" { store.save() } else { store.reset() }
            store.open("gadgets"); store.open("widgets")
            store.setHost("auto")
            sent = answer(op, host: "mac") && dropOlder("lifecycle-get", "widgets") && answer("lifecycle-get", host: "mac")
            check("settings: \(op) answered after you came back keeps the host picked since", sent && store.lifecycleLoaded && shows("auto") && !store.lifecycleEdited)
            replyAll("Sent")
        }

        // Use default on a page whose load failed, after a host pick: the default's host shows, and counts as your change
        var cleared = [Bool]()
        store.hostSync.update = { _, _, clear in cleared.append(clear) }
        store.open("gadgets"); store.open("widgets")
        sent = reply("lifecycle-get", "widgets", "host is down", fails: true)
        store.setHost("mac"); sent = answer("host-set", host: "mac") && sent
        store.reset(); cleared = []
        sent = answer("lifecycle-reset", host: "server") && answer("lifecycle-get", host: "server") && sent
        check("settings: Use default on a page that didn't load drops the host you picked", sent && store.lifecycleLoaded && shows("server") && cleared == [true])
        replyAll("Sent")

        // Two auto-run switches saved, the second answered first, then away and back: the first's answer is no longer the latest
        store.setAuto("ci", 0); store.setAuto("threads", 0)
        let firstAuto = asks.firstIndex { $0.op == "autorun-set" }.map { asks.remove(at: $0) }
        sent = reply("autorun-set", "widgets", "both")
        store.open("gadgets"); store.open("widgets")
        firstAuto?.done(body("autorun-set", "widgets", "first"))
        sent = dropOlder("autorun-get", "widgets") && !store.autoLoaded && reply("autorun-get", "widgets", "both") && sent
        check("settings: an older auto-run save answered before the page you came back to loads never hides a newer one", firstAuto != nil && sent && Set(store.autoOn.keys) == ["both"])
        replyAll("x")

        // An auto-run switch flipped while an older load is out: the load's reply doesn't flip it back
        store.pick("widgets"); store.setAuto("ci", 0)
        sent = reply("autorun-get", "widgets", "stale")
        check("settings: an auto-run switch isn't flipped back by a load that was already on its way", sent && store.autoOn["ci"] == 0 && store.autoOn["stale"] == nil)
        replyAll("x")

        // A failed prompt's error goes when another prompt is opened; a config save that fails mid-load leaves a reopen able to load it
        store.open("gizmos")
        sent = reply("lifecycle-get", "gizmos", "R") && reply("autorun-get", "gizmos", "ci") && reply("prompt-get", "gizmos/review", "host is down", fails: true)
        let said = sent && store.repoError == "host is down"
        store.open("gizmos", kind: "ci")
        check("settings: opening another prompt clears the last one's load error", said && store.repoError.isEmpty && !store.promptLoaded)
        store.setConfig("name", "x")
        sent = reply("repo-config-set", "gizmos", "host is down", fails: true) && reply("repo-config-get", "gizmos", "")
        let dropped = sent && store.cfgKeys.isEmpty
        store.open("gizmos")
        check("settings: a config load dropped by a save that failed is asked for again on reopening",
              dropped && reply("repo-config-get", "gizmos", "") && store.cfgKeys.count == 1)
    }
    _ = (mainC.localShown, mainC.hostPending, mainC.shortcut, mainC.pasteFiles())
    mainC.dockIcon = "Default"
    // Legacy gemini-4-neon migration on session 0 (uses isolated unittest UserDefaults)
    ud.set("gemini-4-neon", forKey: "model")
    let migC = Core(session: 0)
    let migrated = ud.string(forKey: "model") == "gemini-4-neon-medium" && migC.msgs.contains { $0.text.contains("agy") }
    // maxTotal (>20 MB) refusal in Core.attach
    let bigChunk = Data(repeating: 0x41, count: 4 << 20)
    mainC.files = (0..<4).map { ChatFile(name: "f\($0).png", kind: "image", data: bigChunk, thumb: nil) }
    mainC.attach(Data(repeating: 0x41, count: 4_500_000), name: "f5.png")
    RunLoop.main.run(until: Date() + 0.1)
    check("core: RulesStore round-trip, removeRepo, legacy gemini-4-neon migration, and helpers",
          loadedBoth && keptOnErr && removedOk && rs.instructions == "Be brief" && migrated && !bigChunk.isEmpty)

    // 12. Per-project host setting, resolution, snapshot/tree merging, and project switch clearing chat context onto target host
    let hostMap = parseRepoHosts([
        "greenlight-ios": ["mode": "mac", "target": "mac", "needs_mac": true, "reason": "Xcode project"],
        "greenlight": ["mode": "auto", "target": "mac", "needs_mac": true, "reason": "macOS/iOS app"],
        "backend": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""],
        "api": ["mode": "server", "target": "server", "needs_mac": false, "reason": ""],
    ])
    let hostProjs: [[String: Any]] = [
        ["id": "pios", "name": "iOS", "repos": ["org/greenlight-ios"], "paths": ["/w/ios"]],
        ["id": "pgl", "name": "Greenlight", "repos": ["greenlight"], "paths": ["/w/gl"]],
        ["id": "papi", "name": "API", "repos": ["api", "backend"], "paths": ["/w/api"]],
    ]
    check("project host: server default for All/server repos, local for mac/auto-mac projects, mixed -> server",
          resolveProjectHost(only: nil, projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["pios"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["pgl"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["pios", "pgl"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["pios", "papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "local") == "local"
          && lookupRepoHost("org/greenlight-ios", in: hostMap)?.target == "mac"
          && lookupRepoHost("api", in: hostMap)?.target != "mac"
          && hostBadgeName("local", defaultHost: "devbox") == "Mac"
          && hostBadgeName("devbox", defaultHost: "devbox") == "devbox")
    func scoped(up: Bool = false, shown: Bool = true, narrowed: Bool = true, chief: String = "devbox", _ only: [String]) -> Bool {
        basementScopesChief(upstairs: up, basementShown: shown, centerNarrowed: narrowed, chiefHost: chief,
                            basementHost: resolveProjectHost(only: only, projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox"))
    }
    check("Chief's scope: the Basement's pick only while it's the floor that's up (upstairs, even with the Center shown under it), the Center narrowed, on Chief's host",
          scoped(["papi"]) && scoped(chief: "local", ["pios"]) && !scoped(["pios"]) && !scoped(chief: "local", ["papi"])
          && !scoped(up: true, ["papi"]) && !scoped(shown: false, ["papi"]) && !scoped(narrowed: false, ["papi"]))

    let mergedSnap = mergeSnapshots(
        ["ts": 10, "scanned": 10, "pucks": [["name": "srv-1", "path": "/srv/1", "nativeHost": true]], "trees": [["path": "/mac/1", "nativeHost": false], ["path": "/srv/tree", "nativeHost": true]]],
        ["ts": 12, "scanned": 12, "pucks": [
            ["name": "srv-1", "path": "/srv/1", "nativeHost": false],
            ["name": "mac-1", "path": "/mac/1", "nativeHost": true],
        ], "trees": [["path": "/srv/1", "nativeHost": false]]],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let runwayMerged = mergeSnapshots(["merged": [["name": "a"]]], ["merged": [["name": "b"]]], primaryHost: "devbox", secondaryHost: "local")?["merged"] as? [[String: Any]]
    check("Runway's merged changes come from both hosts, each tagged with its own", runwayMerged?.compactMap { $0["_runHost"] as? String } == ["devbox", "local"]
          && mergedSnap?["merged"] == nil)
    let mergedSnapPrimaryErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "scan_started": 8, "scan_error": ["ts": 15, "msg": "GitLab login expired", "fix": "run glab auth login, then ↻"], "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let mergedSnapSecondaryErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "scan_error": ["ts": 18, "msg": "Orca unreachable", "fix": "check Orca is running, then ↻"], "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let mergedSnapBothErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "scan_error": ["ts": 15, "msg": "GitLab login expired", "fix": ""], "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "scan_error": ["ts": 20, "msg": "GitHub rate limited", "fix": ""], "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let noBoard: [String: Any] = ["msg": "devbox couldn’t load its workspaces", "why": "needs Python 3.12", "ts": 9]
    let why = { (s: [String: Any]?) in (s?["scan_error"] as? [String: Any])?["why"] as? String }
    check("mergeSnapshots says why the selected host sent no board, until it sends one",
          why(mergeSnapshots(nil, ["ts": 5, "pucks": []], primaryHost: "devbox", secondaryHost: "local", primaryError: noBoard)) == "needs Python 3.12"
          && why(mergeSnapshots(["ts": 6], ["ts": 5], primaryHost: "devbox", secondaryHost: "local", primaryError: noBoard)) == nil)
    // Exercise DashboardStreamCoordinator error propagation in both arrival orders, live push to ready webviews, ready-replay, and recovery
    do {
        var recordedJS = [ObjectIdentifier: [String]]()
        let savedCallJS = callJSObserver
        callJSObserver = { web, fn, json in recordedJS[ObjectIdentifier(web), default: []].append(fn + " " + json) }
        defer { callJSObserver = savedCallJS }

        // Order A: remote error frame before local snapshot, then local snapshot, then server recovers
        let appA = App()
        appA.dashStream.primaryHost = "devbox"
        appA.dashFrame(#"{"error":"Greenlight needs Python 3.12"}"#, server: true)
        let errStoredA = appA.dashStream.serverError?["why"] as? String == "Greenlight needs Python 3.12"
        appA.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":10,"pucks":[]}"#, server: false)
        let mergedErrA = why(appA.dashSnapObj) == "Greenlight needs Python 3.12"
        appA.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":11,"pucks":[]}"#, server: true)
        let clearedA = appA.dashStream.serverError == nil && why(appA.dashSnapObj) == nil

        // Order B: local snapshot first, then ssh exit 255 republishes scan_error, then server recovers
        let appB = App()
        appB.dashStream.primaryHost = "devbox"
        appB.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":10,"pucks":[]}"#, server: false)
        let cleanBeforeB = why(appB.dashSnapObj) == nil
        let savedSshB = sshOverride
        sshOverride = { _, _, _, _, onExit in onExit(255); return Process() }
        appB.dashStream.streamDash()
        appB.dashStream.stopAll()
        sshOverride = savedSshB
        let sshErrB = why(appB.dashSnapObj)?.contains("Can’t reach devbox over ssh") == true
        appB.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":12,"pucks":[]}"#, server: true)
        let clearedB = appB.dashStream.serverError == nil && why(appB.dashSnapObj) == nil

        // Order C: ssh exit 255 with no local snapshot pushes directly to an already-ready webview AND replays to a late-ready webview
        let appC = App()
        appC.dashStream.primaryHost = "devbox"
        let liveWeb = WKWebView(frame: .zero)
        appC.primaryCenter.configureFactories(makeWindow: { NSWindow() }, makeWeb: { liveWeb })
        appC.readyDash = [ObjectIdentifier(liveWeb)]
        sshOverride = { _, _, _, _, onExit in onExit(255); return Process() }
        appC.dashStream.streamDash()
        appC.dashStream.stopAll()
        sshOverride = savedSshB
        let livePushC = (recordedJS[ObjectIdentifier(liveWeb)] ?? []).contains { $0.contains("mc.update") && $0.contains("Can’t reach devbox over ssh") }
        let lateWeb = WKWebView(frame: .zero)
        appC.dashStream.replayInitialBoard(to: lateWeb)
        let lateReplayC = (recordedJS[ObjectIdentifier(lateWeb)] ?? []).contains { $0.contains("mc.update") && $0.contains("Can’t reach devbox over ssh") }

        // Local fast error before webview ready: replayed via waitingDash -> syncDashPaths(), then replaced by full board once it arrives
        let appLocal = App()
        appLocal.dashStream.primaryHost = "local"
        let localLateWeb = WKWebView(frame: .zero)
        appLocal.primaryCenter.configureFactories(makeWindow: { NSWindow() }, makeWeb: { localLateWeb })
        appLocal.waitingDash = [ObjectIdentifier(localLateWeb)]
        appLocal.dashFrame(#"{"error":"Greenlight needs Python 3.12"}"#, server: true)
        appLocal.syncDashPaths()
        let localReplayErr = appLocal.readyDash.contains(ObjectIdentifier(localLateWeb))
            && (recordedJS[ObjectIdentifier(localLateWeb)] ?? []).contains { $0.contains("mc.update") && $0.contains("Greenlight needs Python 3.12") }
        appLocal.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":15,"pucks":[]}"#, server: true)
        let localBoardWeb = WKWebView(frame: .zero)
        appLocal.dashStream.replayInitialBoard(to: localBoardWeb)
        let localReplayBoard = (recordedJS[ObjectIdentifier(localBoardWeb)] ?? []).contains { $0.contains("mc.update") && $0.contains("\"pucks\"") && !$0.contains("Greenlight needs Python 3.12") }

        // a stream that can't start says why, on a cloned build in words it can act on (quoting spaced/metacharacter paths)
        let why2 = { (h: String, rc: Int32, b: Bool, c: String?) in DashboardStreamCoordinator.streamFailure(h, rc, bundled: b, code: c) ?? "" }
        check("stream: no scripts, another version, no python3 and no ssh each say so and what to do; an ordinary end says nothing",
              why2("devbox", 2, false, nil).contains("README") && why2("devbox", 2, true, nil).contains("Set Up Greenlight")
              && why2("devbox", misfit, false, "~/.claude/skills/greenlight").contains("git -C ~/.claude/skills/greenlight pull")
              && why2("devbox", misfit, false, "~/my's dir/greenlight").contains(#"git -C "$HOME"/'my'\''s dir/greenlight' pull"#)
              && why2("local", 127, false, nil).contains("python3") && why2("devbox", 255, false, nil).contains("ssh")
              && why2("local", 255, false, nil).isEmpty && why2("devbox", 0, false, nil).isEmpty && why2("devbox", 1, false, nil).isEmpty)

        // a lost frame restarts both server and local streams immediately, and the dying process's exit leaves the replacement alone
        final class TestBox<T>: @unchecked Sendable { var v: T; init(_ v: T) { self.v = v } }
        let appR = App(); appR.dashStream.primaryHost = "devbox"; appR.dashStream.macSideOverride = true
        var serverStarts = 0, localStarts = 0
        let oldServerExited = TestBox(false), oldLocalExited = TestBox(false)
        sshOverride = { remote, h, _, _, onExit in
            guard remote.contains("dash.py stream") else { return Process() }
            let isServer = !isLocalHost(h)
            if isServer { serverStarts += 1 } else { localStarts += 1 }
            let idx = isServer ? serverStarts : localStarts
            let p = Process(); p.executableURL = URL(fileURLWithPath: "/bin/sleep"); p.arguments = ["30"]
            p.standardInput = Pipe()
            p.terminationHandler = { _ in DispatchQueue.main.async {
                onExit(15)
                if idx == 1 { if isServer { oldServerExited.v = true } else { oldLocalExited.v = true } }
            } }
            try? p.run(); return p
        }
        appR.dashStream.streamDash()
        let firstServerProc = appR.dashStream.dashProc
        appR.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":10,"pucks":[]}"#, server: true)
        appR.dashFrame(#"{"kind":"delta","seq":5,"rev":5,"base_seq":4,"ts":11}"#, server: true)
        let secondServerProc = appR.dashStream.dashProc
        let oldServerDone = spin(until: { oldServerExited.v })
        let serverReplacedClean = oldServerDone && serverStarts == 2 && secondServerProc !== firstServerProc && secondServerProc?.isRunning == true
            && ((try? (secondServerProc?.standardInput as? Pipe)?.fileHandleForWriting.write(contentsOf: Data("\n".utf8))) != nil)

        appR.dashStream.streamLocalDash()
        let firstLocalProc = appR.dashStream.localDashProc
        appR.dashFrame(#"{"kind":"full","seq":1,"rev":1,"ts":10,"pucks":[]}"#, server: false)
        appR.dashFrame(#"{"kind":"delta","seq":5,"rev":5,"base_seq":4,"ts":11}"#, server: false)
        let secondLocalProc = appR.dashStream.localDashProc
        let oldLocalDone = spin(until: { oldLocalExited.v })
        let localReplacedClean = oldLocalDone && localStarts == 2 && secondLocalProc !== firstLocalProc && appR.dashStream.localDashProc === secondLocalProc
            && secondLocalProc?.isRunning == true
            && ((try? (secondLocalProc?.standardInput as? Pipe)?.fileHandleForWriting.write(contentsOf: Data("\n".utf8))) != nil)
        appR.dashStream.stopAll(); sshOverride = savedSshB
        check("stream: a missed frame restarts server and local streams without the old exit breaking the new one (server=\(serverStarts), local=\(localStarts))",
              serverReplacedClean && localReplacedClean)

        let mixedFrame = DashboardStreamCoordinator.frameObject(
            #"{"goal":"ship \ud83d now","low":"bad \ude80 end","n":"\ud83d\ude80","hh":"\ud83d\ud83d\ude80","lh":"\ude80\ud83d\ude80","lit":"\\ud83d","odd":"\\\ud83d"}"#
        )
        check("stream: a frame has only its lone surrogates repaired, keeping valid pairs and literal backslashes",
              mixedFrame?["goal"] as? String == "ship \u{fffd} now"
              && mixedFrame?["low"] as? String == "bad \u{fffd} end"
              && mixedFrame?["n"] as? String == "🚀"
              && mixedFrame?["hh"] as? String == "\u{fffd}🚀"
              && mixedFrame?["lh"] as? String == "\u{fffd}🚀"
              && mixedFrame?["lit"] as? String == #"\ud83d"#
              && mixedFrame?["odd"] as? String == "\\\u{fffd}"
              && DashboardStreamCoordinator.frameObject(#"{"n":"\ud83d\ude80"}"#)?["n"] as? String == "🚀")

        // the same through the stream's own line callback; a log line that only holds JSON is no frame
        let appF = App(); appF.dashStream.primaryHost = "devbox"
        var frameLine: ((String) -> Void)?
        sshOverride = { remote, _, _, onLine, _ in if remote.contains("dash.py stream") { frameLine = onLine }; return Process() }
        appF.dashStream.streamDash()
        frameLine?(#"{"kind":"full","seq":1,"rev":1,"ts":10,"pucks":[],"scan_error":{"msg":"half \ud83d here"}}"#)
        frameLine?(#"warning: {"status":"retrying"}"#)
        let streamedMsg = { (appF.dashStream.serverStreamState.lastSnap?["scan_error"] as? [String: Any])?["msg"] as? String }
        let halfEmojiIn = spin(until: { streamedMsg() == "half \u{fffd} here" })
        frameLine?(#"{"kind":"heartbeat","seq":2,"ts":11}"#)
        let beatIn = spin(until: { appF.dashStream.serverStreamState.lastSeq == 2 })
        check("stream: a frame with half an emoji reaches the board, and a log line holding JSON doesn't replace it",
              halfEmojiIn && beatIn && streamedMsg() == "half \u{fffd} here")
        // a gap once the process has ended leaves its pending restart alone: the stream is still the current one
        frameLine?(#"{"kind":"delta","seq":7,"rev":7,"base_seq":6,"ts":12}"#)
        let gapSeen = spin(until: { appF.dashStream.serverStreamState.lastSnap == nil })
        frameLine?(#"{"kind":"full","seq":8,"rev":8,"ts":13,"pucks":[]}"#)
        check("stream: a missed frame with no process running doesn't call off its restart",
              gapSeen && spin(until: { appF.dashStream.serverStreamState.lastSeq == 8 }))
        appF.dashStream.stopAll(); sshOverride = savedSshB

        // tailOutbox real-shell check: rebuilt shorter/empty outbox resets to 0 and replays, unchanged and first-run skip seen lines
        do {
            final class TailBuf: @unchecked Sendable { let lock = NSLock(); var data = Data() }
            let outboxDir = FileManager.default.temporaryDirectory.appendingPathComponent("gl-outbox-test-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: outboxDir, withIntermediateDirectories: true)
            let boxURL = outboxDir.appendingPathComponent("outbox.jsonl")
            let testH = "rebuilt-box"
            defer {
                try? FileManager.default.removeItem(at: outboxDir)
                ud.removeObject(forKey: "seen-\(hostNorm(testH))"); ud.removeObject(forKey: Core.lastLineKey(testH))
                sshOverride = savedSshB
            }
            let outboxC = Core(session: -9015)
            defer {
                try? FileManager.default.removeItem(at: outboxC.transcriptFile)
                try? FileManager.default.removeItem(at: outboxC.questionsURL)
            }
            let startLine = TestBox("")
            func startRealTail(home: String? = nil) -> (Process, Pipe) {
                startLine.v = ""
                var started: (Process, Pipe)?
                sshOverride = { remote, _, stdin, onLine, _ in
                    let p = Process(); p.executableURL = URL(fileURLWithPath: "/bin/sh"); p.arguments = ["-c", remote]
                    let inp = Pipe(); p.standardInput = inp
                    let pipe = Pipe(); p.standardOutput = pipe; p.standardError = FileHandle.nullDevice
                    let tb = TailBuf()
                    pipe.fileHandleForReading.readabilityHandler = { fh in
                        let chunk = fh.availableData
                        guard !chunk.isEmpty else { fh.readabilityHandler = nil; return }
                        var lines = [String]()
                        tb.lock.lock()
                        tb.data.append(chunk)
                        while let nl = tb.data.firstIndex(of: 10) {
                            let lineData = tb.data.prefix(upTo: nl)
                            tb.data.removeSubrange(...nl)
                            if let s = String(data: lineData, encoding: .utf8) { lines.append(s) }
                        }
                        tb.lock.unlock()
                        if !lines.isEmpty { DispatchQueue.main.async {
                            for l in lines {
                                if l.hasPrefix("#start ") { startLine.v = l }
                                onLine(l)
                            }
                        } }
                    }
                    try? p.run()
                    try? inp.fileHandleForWriting.write(contentsOf: Data(stdin.utf8)); try? inp.fileHandleForWriting.close()
                    started = (p, pipe)
                    return p
                }
                outboxC.tailOutbox(on: testH, home: home ?? outboxDir.path)
                return started!
            }
            let stopTail: (Process, Pipe) -> Void = { p, pipe in
                pipe.fileHandleForReading.readabilityHandler = nil
                if p.isRunning { p.terminate(); p.waitUntilExit() }
            }
            let appendLine: (String) throws -> Void = { line in
                let fh = try FileHandle(forWritingTo: boxURL)
                defer { try? fh.close() }
                try fh.seekToEnd()
                try fh.write(contentsOf: Data((line + "\n").utf8))
            }

            // 1. Rebuilt host (seen=50, file has 2 lines): replays both from start and receives newly appended 3rd
            try (#"{"text":"First?","key":"rb1"}"# + "\n" + #"{"text":"Second?","key":"rb2"}"# + "\n").write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.questions = []; outboxC.setSeen(50, testH); ud.set(#"{"text":"On the old host","key":"old"}"#, forKey: Core.lastLineKey(testH))
            let (p1, pipe1) = startRealTail()
            let replayedBoth = spin(until: { startLine.v == "#start 0 2" && outboxC.seen(testH) == 2 && outboxC.waiting.map(\.key) == ["rb1", "rb2"] })
            let gotThird: Bool = try { defer { stopTail(p1, pipe1) }
                try appendLine(#"{"text":"Third?","key":"rb3"}"#)
                return spin(until: { outboxC.seen(testH) == 3 && outboxC.waiting.contains { $0.key == "rb3" } })
            }()

            // 2. Rebuilt empty host (seen=50, file has 0 lines): resets seen to 0 and receives next append
            try "".write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.questions = []; outboxC.setSeen(50, testH)
            let (p2, pipe2) = startRealTail()
            let resetEmpty = spin(until: { startLine.v == "#start 0 0" && outboxC.seen(testH) == 0 })
            let gotAfterEmpty: Bool = try { defer { stopTail(p2, pipe2) }
                try appendLine(#"{"text":"After empty?","key":"rb4"}"#)
                return spin(until: { outboxC.seen(testH) == 1 && outboxC.waiting.map(\.key) == ["rb4"] })
            }()

            // 3. Unchanged outbox (seen=2, file has 2 lines): skips existing 2 and delivers only newly appended 3rd
            try (#"{"text":"Old1?","key":"old1"}"# + "\n" + #"{"text":"Old2?","key":"old2"}"# + "\n").write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.questions = []; outboxC.setSeen(2, testH)
            let (p3, pipe3) = startRealTail()
            let startedSame = spin(until: { startLine.v == "#start 2 2" })
            let gotOnlyNew: Bool = try { defer { stopTail(p3, pipe3) }
                try appendLine(#"{"text":"New3?","key":"new3"}"#)
                return spin(until: { outboxC.seen(testH) == 3 && outboxC.waiting.map(\.key) == ["new3"] })
            }()

            // 4. First run (seen=-1, file has 2 lines): starts at end, skips existing 2, delivers newly appended 3rd
            try (#"{"text":"Init1?","key":"init1"}"# + "\n" + #"{"text":"Init2?","key":"init2"}"# + "\n").write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.questions = []; ud.removeObject(forKey: "seen-\(hostNorm(testH))")
            let (p4, pipe4) = startRealTail()
            let startedFresh = spin(until: { startLine.v == "#start 2 2" && outboxC.seen(testH) == 2 })
            let gotOnlyFresh: Bool = try { defer { stopTail(p4, pipe4) }
                try appendLine(#"{"text":"Fresh3?","key":"fresh3"}"#)
                return spin(until: { outboxC.seen(testH) == 3 && outboxC.waiting.map(\.key) == ["fresh3"] })
            }()

            // 5. None of these is a rebuilt host, so a reconnect keeps the place and never reopens what was answered
            let answered: ([String]) -> Void = { keys in
                outboxC.questions = keys.map { k in
                    var q = Question(text: "\(k)?", options: [], ping: true, key: k)
                    q.host = testH; q.answer = "Yes"
                    return q
                }
            }
            let line = { (k: String) in #"{"text":"\#(k)?","key":"\#(k)"}"# }
            // a. a last line without its newline (a killed append): it was counted when the connection dropped
            try "\(line("a1"))\n\(line("a2"))\n{\"text\":\"cut".write(to: boxURL, atomically: true, encoding: .utf8)
            answered(["a1", "a2"]); outboxC.setSeen(3, testH)
            let (p5a, pipe5a) = startRealTail()
            let partialKept = spin(until: { startLine.v == "#start 3 2" })
            let partialNext: Bool = try { defer { stopTail(p5a, pipe5a) }
                try appendLine("\n" + line("a4"))  // what outbox() writes after a killed append: the newline first
                return spin(until: { outboxC.waiting.map(\.key) == ["a4"] }) && outboxC.seen(testH) == 4
            }()
            // b. the outbox was replaced under a running tail -F, which took the new file's two lines (50 + 2)
            try "\(line("b1"))\n".write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.setSeen(50, testH)
            outboxC.ping(line("b1"), from: testH); outboxC.ping(line("b2 *[x]"), from: testH)
            try appendLine(line("b2 *[x]")); try appendLine(line("b3"))  // b3 came while the connection was down
            answered(["b1", "b2 *[x]"])
            let (p5b, pipe5b) = startRealTail()
            let replacedKept = spin(until: { startLine.v == "#start 2 3" && outboxC.waiting.map(\.key) == ["b3"] }) && outboxC.seen(testH) == 3
            stopTail(p5b, pipe5b)
            // the same with a line longer than one argument may be on Linux: a long agent message
            let long = #"{"text":"\#(String(repeating: "All checks passed. ", count: 10_000))?","key":"l2"}"#
            try "\(line("l1"))\n".write(to: boxURL, atomically: true, encoding: .utf8)
            outboxC.setSeen(50, testH)
            outboxC.ping(line("l1"), from: testH); outboxC.ping(long, from: testH)
            try appendLine(long); try appendLine(line("l3"))
            answered(["l1", "l2"])
            let (p5l, pipe5l) = startRealTail()
            let longKept = spin(until: { startLine.v == "#start 2 3" && outboxC.waiting.map(\.key) == ["l3"] }) && outboxC.seen(testH) == 3
            stopTail(p5l, pipe5l)
            // c. an outbox that's there and can't be read right now
            try "\(line("c1"))\n\(line("c2"))\n".write(to: boxURL, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: boxURL.path)
            answered(["c1", "c2"]); outboxC.setSeen(2, testH)
            let (p5c, pipe5c) = startRealTail()
            let gaveUp = spin(until: { !p5c.isRunning }) && startLine.v.isEmpty  // a running tail would print all of it once it could
            stopTail(p5c, pipe5c)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: boxURL.path)
            try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: outboxDir.path)  // its folder, likewise
            let (p5c1, pipe5c1) = startRealTail()
            var gaveUpFolder = spin(until: { !p5c1.isRunning }) && startLine.v.isEmpty
            stopTail(p5c1, pipe5c1)
            let (p5c0, pipe5c0) = startRealTail(home: outboxDir.path + "/shut/greenlight")  // and one further up
            gaveUpFolder = spin(until: { !p5c0.isRunning }) && startLine.v.isEmpty && gaveUpFolder
            stopTail(p5c0, pipe5c0)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: outboxDir.path)
            let (p5c2, pipe5c2) = startRealTail()
            let backAt2 = spin(until: { startLine.v == "#start 2 2" })
            let unreadableKept: Bool = try { defer { stopTail(p5c2, pipe5c2) }
                try appendLine(line("c3"))
                return spin(until: { outboxC.waiting.map(\.key) == ["c3"] }) && outboxC.seen(testH) == 3 && gaveUp && gaveUpFolder && backAt2
            }()
            // d. a blank line among the others is one of the file's lines, the first one in too
            try "\(line("d1"))\n\n\(line("d3"))\n".write(to: boxURL, atomically: true, encoding: .utf8)
            answered(["d1"]); outboxC.setSeen(1, testH)
            let (p5d, pipe5d) = startRealTail()
            let blankCounted = spin(until: { outboxC.waiting.map(\.key) == ["d3"] }) && outboxC.seen(testH) == 3
            stopTail(p5d, pipe5d)

            // 6. Premature disconnect after startup lines before #start must not drift seen (neither from 6 nor from fresh -1)
            let preDropBanner: (Int?) -> Int = { initial in
                if let initial { outboxC.setSeen(initial, testH) } else { ud.removeObject(forKey: "seen-\(hostNorm(testH))") }
                sshOverride = { _, _, _, onLine, _ in
                    onLine("Welcome to devbox")
                    onLine("\u{1b}]0;devbox\u{07}")
                    return Process()
                }
                outboxC.tailOutbox(on: testH, home: outboxDir.path)
                return outboxC.seen(testH)
            }
            let preDropKeptSeen = preDropBanner(6) == 6 && preDropBanner(nil) == -1

            // 7. Missing Greenlight home directory at launch with seen unset: still emits #start 0 0 and delivers pings once created
            let missingDir = outboxDir.appendingPathComponent("fresh-host-home")
            outboxC.questions = []; ud.removeObject(forKey: "seen-\(hostNorm(testH))")
            let (p8, pipe8) = startRealTail(home: missingDir.path)
            let missingStartOk = spin(until: { startLine.v == "#start 0 0" && outboxC.seen(testH) == 0 && outboxC.outboxEnd[hostNorm(testH)] == 0 })
            let missingGotPing: Bool = try { defer { stopTail(p8, pipe8) }
                try FileManager.default.createDirectory(at: missingDir, withIntermediateDirectories: true)
                try (#"{"text":"First on fresh host?","key":"fresh-dir-1"}"# + "\n")
                    .write(to: missingDir.appendingPathComponent("outbox.jsonl"), atomically: true, encoding: .utf8)
                return spin(until: { outboxC.seen(testH) == 1 && outboxC.waiting.map(\.key) == ["fresh-dir-1"] })
            }()

            check("core: tailOutbox resets to 0 on a shorter or empty replacement outbox and skips seen lines when unchanged or fresh",
                  replayedBoth && gotThird && resetEmpty && gotAfterEmpty && startedSame && gotOnlyNew && startedFresh && gotOnlyFresh)
            check("core: a reconnect keeps its place past a last line without its newline", partialKept && partialNext)
            check("core: a reconnect after the outbox was replaced under a running tail takes only what's new", replacedKept)
            check("core: a reconnect finds its place after a very long line too", longKept)
            check("core: an outbox that can't be read is tried again, from the same place", unreadableKept)
            check("core: a blank line in an outbox counts as one of its lines", blankCounted)
            check("core: a host's last outbox line is never kept where another host's count is",
                  !Core.lastLineKey(testH).hasPrefix("seen-"))
            check("core: tailOutbox ignores startup output before #start on premature disconnect", preDropKeptSeen)
            check("core: tailOutbox with a missing home directory and unset seen emits #start 0 0 and delivers pings once created",
                  missingStartOk && missingGotPing)

            // 8. tailOutbox terminates any previous outboxProc on replace and refuses to start while Core.quitting
            let prevQuitting = Core.quitting
            defer { Core.quitting = prevQuitting }
            let (p9, pipe9) = startRealTail(home: outboxDir.path)
            _ = spin(until: { startLine.v.hasPrefix("#start ") })
            let (p10, pipe10) = startRealTail(home: outboxDir.path)
            let prevEndedOnReplace = spin(until: { !p9.isRunning })
            pipe9.fileHandleForReading.readabilityHandler = nil
            outboxC.stopOutbox()
            let stoppedByStopOutbox = spin(until: { !p10.isRunning })
            pipe10.fileHandleForReading.readabilityHandler = nil
            Core.quitting = true
            var spawnedWhileQuitting = false
            sshOverride = { _, _, _, _, _ in spawnedWhileQuitting = true; return Process() }
            outboxC.tailOutbox(on: testH, home: outboxDir.path)
            check("core: tailOutbox replaces old tail without leaking and refuses to spawn while quitting",
                  prevEndedOnReplace && stoppedByStopOutbox && !spawnedWhileQuitting)

            // 9. Wake, screen wake, and network roam restart remote outbox immediately, clear caught-up/replayed state, and bypass 15s backoff
            Core.quitting = false
            let prevOutboxNow = Core.outboxNow, prevOutboxGrace = Core.outboxGrace
            let prevQuiet = ud.bool(forKey: "quiet")
            var wakeCal = Calendar(identifier: .gregorian)
            wakeCal.timeZone = TimeZone(secondsFromGMT: 0)!
            let wakeAt: (Int, Int) -> Date = { d, h in
                wakeCal.date(from: DateComponents(timeZone: wakeCal.timeZone, year: 2026, month: 4, day: d, hour: h))!
            }
            var fakeNow = wakeAt(6, 22)
            var fakeClock = wakeAt(7, 4)
            Core.outboxNow = { fakeNow }
            Core.outboxGrace = Core.defaultOutboxGrace
            ud.set(false, forKey: "quiet")
            let wakeApp = App()
            let prevAway = wakeApp.greenlight.settings.awayHoursConfig
            let prevBudget = wakeApp.greenlight.bannerBudget
            wakeApp.greenlight.settings.awayHoursEnabled = true
            wakeApp.greenlight.settings.awayStartMinutes = 180
            wakeApp.greenlight.settings.awayEndMinutes = 480
            wakeApp.greenlight.bannerBudget = -1
            wakeApp.greenlight.awayCalendar = wakeCal
            wakeApp.greenlight.awayClock = { fakeClock }
            defer {
                Core.outboxNow = prevOutboxNow
                Core.outboxGrace = prevOutboxGrace
                ud.set(prevQuiet, forKey: "quiet")
                wakeApp.greenlight.settings.awayHoursEnabled = prevAway.enabled
                wakeApp.greenlight.settings.awayStartMinutes = prevAway.startMinutes
                wakeApp.greenlight.settings.awayEndMinutes = prevAway.endMinutes
                wakeApp.greenlight.bannerBudget = prevBudget
                wakeApp.greenlight.stopOutbox()
                wakeApp.greenlight.questions = []
                wakeApp.dashStream.stopAll()
                wakeApp.wakeWork?.cancel()
                wakeApp.timer?.invalidate()
            }
            var spawnCount = 0
            var spawnedProcs = [Process]()
            var emitLine: ((String) -> Void)?
            var emitExit: ((Int32) -> Void)?
            sshOverride = { remote, _, _, onLine, onExit in
                guard remote.contains("outbox.jsonl") else { return Process() }
                spawnCount += 1
                emitLine = onLine
                emitExit = onExit
                let sleepP = Process()
                sleepP.executableURL = URL(fileURLWithPath: "/bin/sleep")
                sleepP.arguments = ["60"]
                sleepP.standardOutput = FileHandle.nullDevice
                sleepP.standardError = FileHandle.nullDevice
                try? sleepP.run()
                spawnedProcs.append(sleepP)
                return sleepP
            }
            defer {
                for sp in spawnedProcs where sp.isRunning { sp.terminate() }
            }
            // Local-only tail or unstarted Core: restartRemoteOutbox is a no-op
            let neverStartedNoOp = !wakeApp.greenlight.restartRemoteOutbox()
            wakeApp.greenlight.tailOutbox(on: "local", home: outboxDir.path)
            let localOnlyNoOp = !wakeApp.greenlight.restartRemoteOutbox() && spawnCount == 1
            wakeApp.greenlight.stopOutbox()
            spawnCount = 0

            // Remote tail running pre-sleep: #start at day 6 22:00, two away-held pings at day 7 04:00 (one resolved during sleep)
            wakeApp.greenlight.tailOutbox(on: testH, home: outboxDir.path)
            let preSleepProc = spawnedProcs.last
            emitLine?("#start 0 0")
            fakeNow = wakeAt(7, 4)
            var staleQ = Question(text: "ws-stale: resolved during sleep?", options: ["ok"], ping: true, ts: wakeAt(7, 4), key: "ws-stale", kind: "goal")
            var openQ = Question(text: "ws-open: still waiting?", options: ["ok"], ping: true, ts: wakeAt(7, 4), key: "ws-open", kind: "goal")
            staleQ.host = testH; staleQ.awayHeldAt = wakeAt(7, 4)
            openQ.host = testH; openQ.awayHeldAt = wakeAt(7, 4)
            wakeApp.greenlight.questions = [staleQ, openQ]
            wakeApp.greenlight.lastBanner = nil
            fakeClock = wakeAt(7, 9)
            fakeNow = wakeAt(7, 9)
            let caughtUpPreWake = wakeApp.greenlight.outboxCaughtUp(testH)

            // System wake: terminates hung pre-sleep proc immediately, resets caught-up/replayed, spawns fresh tail without 15s delay
            wakeApp.handleSystemWake()
            let oldTerminated = spin(until: { preSleepProc?.isRunning == false })
            let replayedWhileConnecting = wakeApp.greenlight.outboxReplayed(testH)
            let caughtUpWhileConnecting = wakeApp.greenlight.outboxCaughtUp(testH)
            // Advance past defaultOutboxGrace (30s): must NOT release stale held ping before new tail sends #start!
            fakeNow = fakeNow.addingTimeInterval(Core.defaultOutboxGrace + 5)
            let flushedBeforeStart = wakeApp.greenlight.flushAwayHeld()
            let stillNotCaughtUp = !wakeApp.greenlight.outboxCaughtUp(testH)

            // New tail connects, replays overnight resolve for ws-stale, waits outboxGrace, then releases only ws-open
            emitLine?("#start 0 1")
            emitLine?(#"{"resolve":"ws-stale","why":"merged"}"#)
            let waitsAfterNewStart = wakeApp.greenlight.flushAwayHeld() == 0
            fakeNow = fakeNow.addingTimeInterval(Core.defaultOutboxGrace + 1)
            let flushedAfterReplay = wakeApp.greenlight.flushAwayHeld()
            let onlyOpenShown = wakeApp.greenlight.lastBanner?["text"] as? String == "ws-open: still waiting?"
                && wakeApp.greenlight.questions.first { $0.key == "ws-stale" }?.answer == "(resolved: merged)"

            // Screen wake coalescing: within 5s of a live launch does not churn; after >= 5s, backward clock jump, or exit restarts
            let countBeforeScreenWake = spawnCount
            fakeNow = fakeNow.addingTimeInterval(10)
            wakeApp.handleScreenWake()
            let restartedAfterGap = spawnCount == countBeforeScreenWake + 1
            fakeNow = fakeNow.addingTimeInterval(1)
            wakeApp.handleScreenWake()
            let coalescedBackToBack = spawnCount == countBeforeScreenWake + 1
            fakeNow = fakeNow.addingTimeInterval(-30)  // backward NTP step must not suppress recovery
            wakeApp.handleScreenWake()
            let restartedOnClockBackstep = spawnCount == countBeforeScreenWake + 2
            fakeNow = fakeNow.addingTimeInterval(1)
            emitExit?(255)  // failed launch within minAge must not stay trapped in 15s backoff on screen wake
            wakeApp.handleScreenWake()
            let restartedAfterEarlyExit = spawnCount == countBeforeScreenWake + 3
            fakeNow = fakeNow.addingTimeInterval(1)
            let deadProc = spawnedProcs.last
            deadProc?.terminate()
            let deadStopped = spin(until: { deadProc?.isRunning == false })
            wakeApp.handleScreenWake()  // process died before onFinish: liveness check must bypass minAge
            let restartedAfterDeadProc = deadStopped && spawnCount == countBeforeScreenWake + 4

            // Network roam & offline recovery: cancels 15s backoff after exit and restarts immediately; initial/unchanged path is a no-op
            let countBeforeBaseline = spawnCount
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0"])  // baseline
            let ignoredBaseline = spawnCount == countBeforeBaseline
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0"])  // unchanged
            let ignoredUnchanged = spawnCount == countBeforeBaseline
            emitExit?(255)  // simulate drop entering 15s backoff
            wakeApp.handleNetworkPathUpdate(satisfied: false, ifaces: [])
            let ignoredDown = spawnCount == countBeforeBaseline
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0"])  // recovered
            let restartedOnRecovery = spawnCount == countBeforeBaseline + 1
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0", "utun4"])  // VPN / interface handoff
            let restartedOnRoam = spawnCount == countBeforeBaseline + 2

            // Expired give-up deadline (>5m offline) + network recovery and brief #start (<30s) + VPN roam must hold stale pings
            emitExit?(255)
            fakeNow = fakeNow.addingTimeInterval(Core.outboxGiveUp + 60)
            var staleNetQ = Question(text: "ws-net-stale: resolved while offline?", options: ["ok"], ping: true, ts: wakeAt(7, 4), key: "ws-net-stale", kind: "goal")
            var openNetQ = Question(text: "ws-net-open: still waiting after roam?", options: ["ok"], ping: true, ts: wakeAt(7, 4), key: "ws-net-open", kind: "goal")
            staleNetQ.host = testH; staleNetQ.awayHeldAt = wakeAt(7, 4)
            openNetQ.host = testH; openNetQ.awayHeldAt = wakeAt(7, 4)
            wakeApp.greenlight.questions = [staleNetQ, openNetQ]
            wakeApp.greenlight.lastBanner = nil
            let expiredBeforeRecovery = wakeApp.greenlight.outboxCaughtUp(testH)
            wakeApp.handleNetworkPathUpdate(satisfied: false, ifaces: [])
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0"])  // recovers after >5m offline
            let heldAfterExpiredRecovery = !wakeApp.greenlight.outboxCaughtUp(testH) && wakeApp.greenlight.flushAwayHeld() == 0
            // Brief #start (<30s) after an expired outboxDown followed by VPN handoff must not snap back to expired outboxDown
            fakeNow = fakeNow.addingTimeInterval(Core.outboxGiveUp + 60)  // expire outboxDown again before #start arrives
            emitLine?("#start 0 1")
            fakeNow = fakeNow.addingTimeInterval(5)
            wakeApp.handleNetworkPathUpdate(satisfied: true, ifaces: ["en0", "utun4"])
            let heldAfterBriefStartRoam = !wakeApp.greenlight.outboxCaughtUp(testH) && wakeApp.greenlight.flushAwayHeld() == 0
            // New tail connects, replays resolve for ws-net-stale, waits outboxGrace, then releases only ws-net-open
            emitLine?("#start 0 1")
            emitLine?(#"{"resolve":"ws-net-stale","why":"merged"}"#)
            let waitsAfterRoamStart = wakeApp.greenlight.flushAwayHeld() == 0
            fakeNow = fakeNow.addingTimeInterval(Core.defaultOutboxGrace + 1)
            let flushedAfterRoamReplay = wakeApp.greenlight.flushAwayHeld()
            let onlyOpenNetShown = wakeApp.greenlight.lastBanner?["text"] as? String == "ws-net-open: still waiting after roam?"
                && wakeApp.greenlight.questions.first { $0.key == "ws-net-stale" }?.answer == "(resolved: merged)"

            check("core: wake restarts remote outbox immediately, resets caught-up past 30s grace until new #start, and suppresses resolved stale pings",
                  neverStartedNoOp && localOnlyNoOp && caughtUpPreWake && spawnCount >= 2 && oldTerminated
                  && !replayedWhileConnecting && !caughtUpWhileConnecting && flushedBeforeStart == 0 && stillNotCaughtUp
                  && waitsAfterNewStart && flushedAfterReplay == 1 && onlyOpenShown)
            check("core: screen wake coalesces back-to-back wakes and NWPathMonitor restarts remote outbox on recovery and interface roam",
                  restartedAfterGap && coalescedBackToBack && restartedOnClockBackstep && restartedAfterEarlyExit
                  && restartedAfterDeadProc
                  && ignoredBaseline && ignoredUnchanged && ignoredDown && restartedOnRecovery && restartedOnRoam
                  && expiredBeforeRecovery && heldAfterExpiredRecovery && heldAfterBriefStartRoam
                  && waitsAfterRoamStart && flushedAfterRoamReplay == 1 && onlyOpenNetShown)
        } catch {
            check("core: tailOutbox real-shell setup (\(error))", false)
        }

        // terminateProcessGroup ends both a shell leader and its background child in the same process group
        do {
            let pidPath = FileManager.default.temporaryDirectory.appendingPathComponent("gl-tpg-\(UUID().uuidString).pid")
            defer { try? FileManager.default.removeItem(at: pidPath) }
            let sh = Process()
            sh.executableURL = URL(fileURLWithPath: "/bin/sh")
            sh.arguments = ["-c", "sleep 60 & echo $! > \(shellQuote(pidPath.path)); wait"]
            sh.standardOutput = FileHandle.nullDevice; sh.standardError = FileHandle.nullDevice
            try sh.run()
            var kidPid: Int32 = 0
            _ = spin(until: {
                if let txt = try? String(contentsOf: pidPath, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
                   let v = Int32(txt), v > 1 { kidPid = v; return true }
                return false
            })
            terminateProcessGroup(sh)
            let shDied = spin(until: { !sh.isRunning })
            let kidDied = kidPid > 1 && spin(until: { kill(kidPid, 0) != 0 && errno == ESRCH })
            if kidPid > 1 && kill(kidPid, 0) == 0 { kill(kidPid, SIGKILL) }
            check("ProcessSSH: terminateProcessGroup terminates both shell leader and child in its process group",
                  shDied && kidDied)
        } catch {
            check("ProcessSSH: terminateProcessGroup setup (\(error))", false)
        }

        // killDescendants (the wedged-app fallback) reaches a job in a group of its own under a shell, not only direct children
        do {
            let pidPath = FileManager.default.temporaryDirectory.appendingPathComponent("gl-kd-\(UUID().uuidString).pid")
            defer { try? FileManager.default.removeItem(at: pidPath) }
            let sh = Process()
            sh.executableURL = URL(fileURLWithPath: "/bin/sh")
            sh.arguments = ["-c", "/bin/sh -c 'set -m; sleep 60 & echo $! > \(pidPath.path); wait'; :"]
            sh.standardOutput = FileHandle.nullDevice; sh.standardError = FileHandle.nullDevice
            try sh.run()
            var kidPid: Int32 = 0
            _ = spin(until: {
                kidPid = (try? String(contentsOf: pidPath, encoding: .utf8)).flatMap { Int32($0.trimmingCharacters(in: .whitespacesAndNewlines)) } ?? 0
                return kidPid > 1
            })
            let ownGroup = kidPid > 1 && getpgid(kidPid) == kidPid
            UITestServer.killDescendants(of: sh.processIdentifier)
            let kidDied = kidPid > 1 && spin(until: { kill(kidPid, 0) != 0 && errno == ESRCH })
            if kidPid > 1 && kill(kidPid, 0) == 0 { kill(kidPid, SIGKILL) }
            sh.terminate()
            check("UITestServer: killDescendants ends a grandchild that leads its own process group", ownGroup && kidDied)
        } catch {
            check("UITestServer: killDescendants setup (\(error))", false)
        }

        // UITestServer watchdog logic and gl-uitest-* tmux socket filtering
        let wdHealthy = UITestServer.watchdogReason(ownerPid: 100, ownerAlive: { _ in true }, socketExists: { true }, idleSeconds: 10, idleLimit: 60) == nil
        let wdOwnerDead = UITestServer.watchdogReason(ownerPid: 100, ownerAlive: { _ in false }, socketExists: { true }, idleSeconds: 0, idleLimit: 60) == .ownerExited
        let wdSocketGone = UITestServer.watchdogReason(ownerPid: nil, ownerAlive: { _ in true }, socketExists: { false }, idleSeconds: 0, idleLimit: 60) == .socketGone
        let wdIdle = UITestServer.watchdogReason(ownerPid: nil, ownerAlive: { _ in true }, socketExists: { true }, idleSeconds: 61, idleLimit: 60) == .idleTimeout
        let wdIdleOff = UITestServer.watchdogReason(ownerPid: nil, ownerAlive: { _ in true }, socketExists: { true }, idleSeconds: 99999, idleLimit: nil) == nil
        let wdSocks = UITestServer.uitestTmuxSockets(
            env: ["GREENLIGHT_REMOTE_TMUX_SOCKET": "gl-uitest-abcd1234-remote"],
            defaultSocket: "gl-uitest-abcd1234"
        )
        let wdRealSocks = UITestServer.uitestTmuxSockets(env: ["GREENLIGHT_REMOTE_TMUX_SOCKET": "greenlight"], defaultSocket: "greenlight")
        check("UITestServer: watchdog classifies owner exit, missing socket, and idle timeout and filters only gl-uitest-* tmux sockets",
              wdHealthy && wdOwnerDead && wdSocketGone && wdIdle && wdIdleOff
              && wdSocks == ["gl-uitest-abcd1234", "gl-uitest-abcd1234-remote"] && wdRealSocks.isEmpty)

        // Issue #1184.1: handleClient stamps lastActivity both on arrival and after replying so slow RPCs do not consume idle time
        do {
            var fds: [Int32] = [-1, -1]
            let paired = socketpair(AF_UNIX, SOCK_STREAM, 0, &fds) == 0
            defer { if fds[0] >= 0 { close(fds[0]) } }
            let srv = UITestServer(app: App(), socketPath: "/tmp/gl-uitest-activity-\(UUID().uuidString).sock")
            var arrivalStamp: Date?
            srv.requestHandlerOverride = { _, done in
                arrivalStamp = srv.lastActivityDate
                Thread.sleep(forTimeInterval: 0.15)
                done(["ok": true])
            }
            let payload = Data("{\"op\":\"ping\"}\n".utf8)
            if paired {
                payload.withUnsafeBytes { raw in
                    if let base = raw.baseAddress { _ = write(fds[0], base, raw.count) }
                }
                _ = shutdown(fds[0], SHUT_WR)
                srv.handleClient(fds[1])  // handleClient owns and closes fds[1]
            }
            var replyBuf = [UInt8](repeating: 0, count: 256)
            let n = paired ? read(fds[0], &replyBuf, replyBuf.count) : 0
            let replyStr = n > 0 ? String(decoding: replyBuf.prefix(n), as: UTF8.self) : ""
            let afterStamp = srv.lastActivityDate
            let stampedAfterReply = arrivalStamp.map { afterStamp.timeIntervalSince($0) >= 0.10 } ?? false
            check("UITestServer: handleClient re-stamps lastActivity after replying so slow RPCs do not consume idle timeout",
                  paired && stampedAfterReply && replyStr.contains("\"ok\":true"))
        }

        // primaryHost didSet syncs initialLocalTreesDone only when the host changes
        let hostApp = App()
        hostApp.dashStream.primaryHost = "devbox"
        let remoteFalse = !hostApp.dashStream.initialLocalTreesDone
        hostApp.dashStream.initialLocalTreesDone = true
        hostApp.dashStream.primaryHost = "devbox"
        let sameRemoteKept = hostApp.dashStream.initialLocalTreesDone
        hostApp.dashStream.primaryHost = "local"
        let localTrue = hostApp.dashStream.initialLocalTreesDone

        check("DashboardStreamCoordinator propagates stream errors and ssh 255 to live/late webviews across arrival orders and clears on recovery",
              errStoredA && mergedErrA && clearedA && cleanBeforeB && sshErrB && clearedB && livePushC && lateReplayC
              && localReplayErr && localReplayBoard && remoteFalse && sameRemoteKept && localTrue)

        // Exercise SettingsView.resolveAddRepo across new, unassigned existing, parent-folder existing (incl. same basename), direct existing (non-standard home, symlink, bare ~, and fallback), invalid, mixed, folder error, and empty cases
        let assigned = Set(["a", "b", "foo", "rootdir"])
        let hasProj: (String) -> Bool = { assigned.contains($0) }
        let pNew = SettingsView.resolveAddRepo(response: ["repos": ["/code/c"], "resolved_paths": ["/code/c"]], typedPath: "/code/c", hasProject: hasProj)
        let pBare = SettingsView.resolveAddRepo(response: ["repos": ["/code/widgets/.bare"], "resolved_paths": ["/code/widgets/.bare"]], typedPath: "/code/widgets", hasProject: hasProj)
        check("a bare clone with its worktrees beside it is added under its folder's name, not .bare", pBare == .apply(assign: ["widgets"], pick: "widgets", note: nil))
        let pUnassigned = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/code/d"], "resolved_paths": ["/code"]], typedPath: "/code", hasProject: hasProj)
        let pParent = SettingsView.resolveAddRepo(response: ["repos": ["/code/c"], "existing": ["/code/a", "/code/b"], "resolved_paths": ["/code"]], typedPath: "/code", hasProject: hasProj)
        let pSameLeafParent = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/code/foo/foo"], "resolved_paths": ["/code/foo"]], typedPath: "/code/foo", hasProject: hasProj)
        let pNonStdHomeDirect = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/srv/custom/rootdir/foo"], "resolved_paths": ["/srv/custom/rootdir/foo"]], typedPath: "~/foo", hasProject: hasProj)
        let pSymlinkDirect = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/Volumes/ssd/foo"], "resolved_paths": ["/Volumes/ssd/foo"]], typedPath: "~/link", hasProject: hasProj)
        let pBareTildeDirect = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/srv/custom/rootdir"], "resolved_paths": ["/srv/custom/rootdir"]], typedPath: "~", hasProject: hasProj)
        let pDirectFallback = SettingsView.resolveAddRepo(response: ["repos": [], "existing": ["/code/a"]], typedPath: "/code/a/", hasProject: hasProj)
        let pInvalidOnly = SettingsView.resolveAddRepo(response: ["repos": [], "invalid_repos": ["/code/my repo"]], typedPath: "/code/my repo", hasProject: hasProj)
        let pMixed = SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/my repo"]], typedPath: "/code", hasProject: hasProj)
        let pHints = SettingsView.resolveAddRepo(response: ["repos": ["/code/c"], "invalid_repos": ["/code/my repo"], "hints": ["c: rename it"]], typedPath: "/code", hasProject: hasProj)
        let pFolderErr = SettingsView.resolveAddRepo(response: ["repos": [], "sources": ["folder": ["error": "not a folder: /nope"]]], typedPath: "/nope", hasProject: hasProj)
        let pEmpty = SettingsView.resolveAddRepo(response: ["repos": []], typedPath: "/empty", hasProject: hasProj)
        check("SettingsView.resolveAddRepo uses host resolved_paths for direct match (incl. symlinks/non-standard homes), preserves parent-folder projects, and reports invalid/folder errors",
              pNew == .apply(assign: ["c"], pick: "c", note: nil)
              && pUnassigned == .apply(assign: ["d"], pick: "d", note: nil)
              && pParent == .apply(assign: ["c"], pick: "c", note: nil)
              && pSameLeafParent == .apply(assign: [], pick: "foo", note: nil)
              && pNonStdHomeDirect == .apply(assign: ["foo"], pick: "foo", note: nil)
              && pSymlinkDirect == .apply(assign: ["foo"], pick: "foo", note: nil)
              && pBareTildeDirect == .apply(assign: ["rootdir"], pick: "rootdir", note: nil)
              && pDirectFallback == .apply(assign: ["a"], pick: "a", note: nil)
              && pInvalidOnly == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/My$Code/app"]], typedPath: "/My$Code/app", hasProject: hasProj)
                  == .failed("Greenlight can’t open /My$Code/app: a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[].")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/my repo/.bare"]], typedPath: "/code/my repo/.bare", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/My$Code/app/.bare"]], typedPath: "/My$Code/app/.bare", hasProject: hasProj)
                  == .failed("Greenlight can’t open /My$Code/app/.bare: a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[].")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/repos/../app"]], typedPath: "/repos/../app", hasProject: hasProj)
                  == .failed("Greenlight can’t open /repos/../app: paths with “..” aren’t supported.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/.dotfiles"]], typedPath: "/code/.dotfiles", hasProject: hasProj)
                  == .failed("Greenlight can’t open .dotfiles: folder names starting with “.” aren’t supported.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/.dotfiles/.bare"]], typedPath: "/code/.dotfiles", hasProject: hasProj)
                  == .failed("Greenlight can’t open .dotfiles: folder names starting with “.” aren’t supported.")
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/.dotfiles"]], typedPath: "/code", hasProject: hasProj)
                  == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped .dotfiles: folder names starting with “.” aren’t supported.")
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/.dotfiles"]], typedPath: "/code/.dotfiles", hasProject: hasProj)
                  == .failed("There’s no git repository at /code/.dotfiles.")
              && {
                  let longPath = "/" + String(repeating: "a/", count: 150) + "app"
                  return SettingsView.resolveAddRepo(response: ["invalid_repos": [longPath]], typedPath: longPath, hasProject: hasProj)
                      == .failed("Greenlight can’t open \(longPath): the path is over 301 characters.")
              }()
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/cafe\u{0301}"]], typedPath: "/code/cafe\u{0301}", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/my\u{ff3f}repo"]], typedPath: "/code/my\u{ff3f}repo", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/app\n"]], typedPath: "/code/app\n", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && SettingsView.resolveAddRepo(response: ["invalid_repos": ["/"]], typedPath: "/", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of letters, digits and ._- only.")
              && pMixed == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped my repo: folder names must be letters, digits and ._- only.")
              && pHints == .apply(assign: ["c"], pick: "c", note: "Skipped my repo: folder names must be letters, digits and ._- only.\nc: rename it")
              && pFolderErr == .failed("not a folder: /nope")
              && pEmpty == .failed("There’s no git repository at /empty."))
        let longName = String(repeating: "a", count: 101)
        check("SettingsView.resolveAddRepo gives each skipped invalid repo its exact reason instead of lumping names with paths",
              SettingsView.resolveAddRepo(response: ["invalid_repos": ["/code/\(longName)"]], typedPath: "/code/\(longName)", hasProject: hasProj)
                  == .failed("Greenlight needs a folder name of 100 characters or fewer.")
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/my repo", "/code/\(longName)"]], typedPath: "/code", hasProject: hasProj)
                  == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped my repo (folder names must be letters, digits and ._- only); \(longName) (the folder name is over 100 characters).")
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/My$Sub/app"]], typedPath: "/code", hasProject: hasProj)
                  == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped /code/My$Sub/app: a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[].")
              && SettingsView.validateProjectDir("/srv/../etc", local: true, hostLabel: "this Mac").path == nil
              && SettingsView.validateProjectDir("/srv/../etc", local: true, hostLabel: "this Mac").error == "/srv/../etc: paths with “..” aren’t supported."
              && SettingsView.validateProjectDir("/srv/../\u{0301}etc", local: true, hostLabel: "this Mac").error == "/srv/../\u{0301}etc: paths with “..” aren’t supported."
              && SettingsView.validateProjectDir("/My$Code/app", local: true, hostLabel: "this Mac").error == "/My$Code/app isn't a full path (letters, digits, spaces and . _ - @ + ~ , ( ) # = % ' & [ ] only)."
              && SettingsView.validateProjectDir("/tmp/Alice's Projects/R&D/[team]/v1..v2/", local: true, hostLabel: "this Mac").path == "/tmp/Alice's Projects/R&D/[team]/v1..v2"
              && SettingsView.validateProjectDir("/tmp/Alice'\u{0301}s/repo", local: true, hostLabel: "this Mac").path == "/tmp/Alice'\u{0301}s/repo"
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/My$Sub/a", "/code/My$Sub/b"]], typedPath: "/code", hasProject: hasProj)
                  == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped /code/My$Sub/a, /code/My$Sub/b: a folder above them has a character other than letters, digits, spaces and ._@+~(),#=%-'&[].")
              && SettingsView.resolveAddRepo(response: ["repos": ["/code/good-repo"], "invalid_repos": ["/code/my repo", "/code/My$Sub/app"]], typedPath: "/code", hasProject: hasProj)
                  == .apply(assign: ["good-repo"], pick: "good-repo", note: "Skipped my repo (folder names must be letters, digits and ._- only); /code/My$Sub/app (a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[]).")
              && SettingsView.resolveAddRepo(response: ["repos": [], "invalid_repos": ["/code/my repo", "/code/My$Sub/app"]], typedPath: "/code", hasProject: hasProj)
                  == .failed("Skipped my repo (folder names must be letters, digits and ._- only); /code/My$Sub/app (a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[])."))

        // Exercise SettingsView.assigningProject: valid move, unassign (""), and missing/deleted target project (nil, preserves assignments)
        let projFixture: [[String: Any]] = [
            ["id": "p1", "name": "One", "repos": ["a"]],
            ["id": "p2", "name": "Two", "repos": ["b"]],
        ]
        let moved = SettingsView.assigningProject("a", to: "p2", in: projFixture)
        let unassigned = SettingsView.assigningProject("a", to: "", in: projFixture)
        let missingTarget = SettingsView.assigningProject("a", to: "deleted", in: projFixture)
        check("SettingsView.assigningProject moves, unassigns on empty id, and refuses a deleted project id without stripping assignments",
              (moved?[0]["repos"] as? [String]) == [] && (moved?[1]["repos"] as? [String]) == ["b", "a"]
              && (unassigned?[0]["repos"] as? [String]) == [] && (unassigned?[1]["repos"] as? [String]) == ["b"]
              && missingTarget == nil)

        // Exercise RulesStore.importRun reporting invalid_repos in importDone
        let impMock = MockExecutor { _, _, _ in
            RPCResult(stdout: #"{"repos":["/code/good"],"goals":{},"invalid_repos":["/code/my repo"],"sources":{"folder":{"repos":2,"goals":0}}}"#, stderrTail: "", exitCode: 0)
        }
        let impStore = RulesStore(executor: impMock)
        impStore.importPaths = "/code"
        impStore.importRun(apply: true)
        let longA = "/" + String(repeating: "a/", count: 150) + "app1"
        let longB = "/" + String(repeating: "a/", count: 150) + "app2"
        check("RulesStore.importRun surfaces invalid_repos in importDone",
              impStore.importDone.contains("Imported 1 repo") && impStore.importDone.contains("Skipped my repo: folder names must be letters, digits and ._- only.")
              && RulesStore.skippedRepoNamesNote(["invalid_repos": ["/My$Projects/app"]]) == "Skipped /My$Projects/app: a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[]."
              && RulesStore.skippedRepoNamesNote(["invalid_repos": ["/code/my repo", "/My$Projects/app"]]) == "Skipped my repo (folder names must be letters, digits and ._- only); /My$Projects/app (a folder above it has a character other than letters, digits, spaces and ._@+~(),#=%-'&[])."
              && RulesStore.skippedRepoNamesNote(["invalid_repos": ["/repos/../app", longA]]) == "Skipped /repos/../app (paths with “..” aren’t supported); \(longA) (the path is over 301 characters)."
              && RulesStore.skippedRepoNamesNote(["invalid_repos": [longA, longB]]) == "Skipped \(longA), \(longB): paths over 301 characters aren’t supported.")
    }
    check("mergeSnapshots preserves scan_error across dual-host merges, picks the newer error, and omits scan_started",
          (mergedSnapPrimaryErr?["scan_error"] as? [String: Any])?["msg"] as? String == "GitLab login expired"
          && mergedSnapPrimaryErr?["scan_started"] == nil
          && (mergedSnapSecondaryErr?["scan_error"] as? [String: Any])?["msg"] as? String == "Orca unreachable"
          && (mergedSnapBothErr?["scan_error"] as? [String: Any])?["msg"] as? String == "GitHub rate limited")
    let halves = (mergedSnapPrimaryErr?["halves"] as? [[String: Any]]) ?? []
    check("mergeSnapshots keeps each host's own ts, scan time and scan start beside the max (a frozen half shows; a scan settles its own host's hexes)",
          halves.count == 2 && halves[0]["host"] as? String == "devbox" && halves[0]["ts"] as? Int == 10 && halves[0]["scan_started"] as? Int == 8
          && halves[1]["host"] as? String == "local" && halves[1]["label"] as? String == "Mac" && halves[1]["scanned"] as? Int == 12 && halves[1]["scan_started"] == nil
          && mergedSnapPrimaryErr?["ts"] as? Int == 12
          && (mergeSnapshots(nil, ["ts": 5, "pucks": []], primaryHost: "devbox", secondaryHost: "local")?["halves"] as? [[String: Any]])?.count == 1)
    let mergedPucks = (mergedSnap?["pucks"] as? [[String: Any]]) ?? []
    let mergedSnapTrees = (mergedSnap?["trees"] as? [[String: Any]]) ?? []
    let mergedTrees = mergeTreesPayload(
        ["trees": [["path": "/srv/a", "project": "greenlight", "nativeHost": true]], "panes": ["mc-srv": ["state": "done"]],
         "repoHosts": ["greenlight": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""]], "ts": 200, "scanned": 190],
        ["trees": [["path": "/srv/a", "project": "greenlight", "nativeHost": false],
                   ["path": "/mac/a", "project": "greenlight", "nativeHost": true]], "panes": ["mc-mac": ["state": "working"]],
         "repoHosts": ["greenlight": ["mode": "server", "target": "server", "needs_mac": true, "reason": "macOS/iOS app"]],
         "ts": 210, "scanned": 150, "scan_error": ["msg": "Orca unreachable", "fix": "", "ts": 205]],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let combinedHost = parseRepoHosts(mergedTrees?["repoHosts"])["greenlight"]
    let mergedPanes = (mergedTrees?["panes"] as? [String: Any]) ?? [:]
    let mergedTreeList = (mergedTrees?["trees"] as? [[String: Any]]) ?? []
    let foldedMap = mergeRepoHostMaps([:], parseRepoHosts([
        "ios-app": ["mode": "server", "target": "server", "needs_mac": false, "reason": ""],
        "acme/ios-app": ["mode": "mac", "target": "mac", "needs_mac": true, "reason": "Xcode project"],
    ]))
    let preservedAutoMap = mergeRepoHostMaps([:], parseRepoHosts([
        "mac-app": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""],
        "acme/mac-app": ["mode": "server", "target": "server", "needs_mac": true, "reason": "macOS/iOS app"],
    ]))
    let downgradedMap = setRepoHostInMap(foldedMap, repo: "ios-app",
                                         info: RepoHostInfo(mode: "server", target: "server", needsMac: false, reason: ""))
    let savedOnlyHost = resolveProjectHost(
        only: ["pempty"],
        projList: [["id": "pempty", "name": "Empty", "repos": [String](), "paths": [String]()]],
        savedProjects: [["id": "pempty", "name": "Empty", "repos": ["acme/ios-app"], "dirs": [String]()]],
        repoHosts: foldedMap, defaultHost: "devbox"
    )
    let srvUsage: [[String: Any]] = [["id": "claude", "state": "ok"]], macUsage: [[String: Any]] = [["id": "codex", "state": "na"]]
    let uBoth = mergeSnapshots(["usage": srvUsage], ["usage": macUsage], primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let uMac = mergeTreesPayload(["usage": [[String: Any]]()], ["usage": macUsage], primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let uNone = mergeTreesPayload(["trees": [[String: Any]]()], nil, primaryHost: "devbox", secondaryHost: "local")?["usage"]
    let agentTrees = mergeTreesPayload(
        ["trees": [["path": "/srv/a"], ["path": "/srv/b", "launch_agent": "gemini"]], "agents": ["codex", "claude"]],
        ["trees": [["path": "/mac/a"]], "agents": ["claude"]], primaryHost: "devbox", secondaryHost: "local")
    let agentRows = (agentTrees?["trees"] as? [[String: Any]] ?? []).map { $0["launch_agent"] as? String ?? "" }
    let agentsMacOnly = mergeTreesPayload(nil, ["agents": ["agy"]], primaryHost: "devbox", secondaryHost: "local")?["agents"] as? [String]
    check("merged trees keep the server's default agent, and each row its own host's",
          agentTrees?["agents"] as? [String] == ["codex", "claude"] && agentRows == ["codex", "gemini", "claude"] && agentsMacOnly == ["agy"])
    let listOf: ([String: Any]?, [String: Any]?) -> Bool? = { mergeTreesPayload($0, $1, primaryHost: "devbox", secondaryHost: "local")?["listOk"] as? Bool }
    check("trees merge: listOk is false when either host's listing was incomplete (tmux or an ADE), true when both were complete or said nothing",
          listOf(["listOk": true], ["listOk": true]) == true && listOf(["listOk": false], ["listOk": true]) == false
          && listOf(["listOk": true], ["listOk": false]) == false && listOf(["trees": [[String: Any]]()], nil) == true
          && listOf(nil, ["listOk": true]) == false)  // no server trees: its sessions unknown
    var pubSrv: [String: Any]? = ["trees": [[String: Any]](), "listOk": true], pubMac: [String: Any]? = nil
    let srvOnly = treesToPublish(server: &pubSrv, local: &pubMac, merge: true, primaryHost: "devbox", localPending: true)
    let macFailed = treesToPublish(server: &pubSrv, local: &pubMac, merge: true, primaryHost: "devbox", localPending: false)
    let localOnly = treesToPublish(server: &pubMac, local: &pubSrv, merge: false, primaryHost: "local")
    var noSrv: [String: Any]? = nil, mac: [String: Any]? = ["trees": [[String: Any]](), "listOk": true]
    let srvComing = treesToPublish(server: &noSrv, local: &mac, merge: true, primaryHost: "devbox", serverPending: true)
    mac = ["trees": [[String: Any]](), "listOk": true]
    let srvFailed = treesToPublish(server: &noSrv, local: &mac, merge: true, primaryHost: "devbox", serverPending: false)
    check("trees publish: hostsPending while a host's first trees are coming; not once its fetch failed or when it never runs, nor for one host alone",
          srvOnly?["hostsPending"] as? Bool == true && srvOnly?["listOk"] as? Bool == true
          && macFailed?["hostsPending"] == nil && localOnly?["hostsPending"] == nil
          && srvComing?["hostsPending"] as? Bool == true && srvFailed?["hostsPending"] == nil && srvFailed?["listOk"] as? Bool == false)
    do {
        let localTrees: [String: Any] = ["trees": [["path": "/mac"], ["path": "/both"]]]
        let remote: [String: Any] = ["trees": [["path": "/server"], ["path": "/both"]]]
        func rows(_ server: [String: Any]?) -> [[String: Any]] {
            mergeTreesPayload(server, localTrees, primaryHost: "devbox", secondaryHost: "local")?["trees"] as? [[String: Any]] ?? []
        }
        let failed = rows(afterFetch(remote, got: nil, frameNewer: false))
        check("trees: local lookup stays ready without the server, stale sessions and duplicate native paths are marked",
              rows(nil).first?["_listOk"] as? Bool == true
              && failed.first?["_stale"] as? Bool == true && failed.first?["_listOk"] as? Bool == false
              && failed.last?["_listOk"] as? Bool == true && failed.last?["_runHost"] as? String == "local"
              && failed.first(where: { $0["path"] as? String == "/both" })?["_ambiguous"] as? Bool == true)
    }
    let uDup = mergeSnapshots(["usage": srvUsage], ["usage": srvUsage.map { var m = $0; m["state"] = "failed"; return m }],
                              primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let rescueWin: [[String: Any]] = [["label": "5h", "pct": 20]]
    let rescueMac: [[String: Any]] = [["id": "claude", "state": "ok", "windows": rescueWin]]
    let uRescue = mergeSnapshots(["usage": [["id": "claude", "state": "failed"]]], ["usage": rescueMac],
                                 primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let dirtyUsage: [Any] = [NSNull(), ["id": "claude", "state": "ok"] as [String: Any]]
    let uDirty = mergeSnapshots(["usage": dirtyUsage], nil, primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    check("usage meters: merged snapshots and trees carry each agent once, greenlight's host's first (Mac rescues a failed primary), tolerating bad elements",
          uBoth?.compactMap { $0["id"] as? String } == ["claude", "codex"] && uMac?.compactMap { $0["id"] as? String } == ["codex"]
          && uNone == nil && uDup?.count == 1 && uDup?.first?["state"] as? String == "ok"
          && uRescue?.count == 1 && uRescue?.first?["state"] as? String == "ok"
          && uDirty?.count == 1 && uDirty?.first?["id"] as? String == "claude")
    check("project host: nativeHost wins on paired Orca dedupe, org/repo fold is deterministic, and savedProjects resolves empty-tree projects",
          mergedPucks.count == 2
          && mergedSnapTrees.count == 1 && mergedSnapTrees[0]["path"] as? String == "/srv/tree"
          && mergedPucks.first { $0["name"] as? String == "mac-1" }?["_runHost"] as? String == "local"
          && mergedPucks.first { $0["name"] as? String == "srv-1" }?["_runHost"] as? String == "devbox"
          && mergedTreeList.count == 2
          && mergedTrees?["scanned"] as? Int == 190 && mergedTrees?["ts"] as? Int == 200  // the Basement footer's scan facts: greenlight's host's first
          && mergedTrees?["scan_error"] == nil  // all from greenlight's host: never the Mac's error beside the server's scan time
          && mergedTreeList.first { $0["path"] as? String == "/srv/a" }?["_runHost"] as? String == "devbox"
          && mergedPanes["mc-srv"] != nil && mergedPanes["mc-mac"] != nil
          && combinedHost?.mode == "auto" && combinedHost?.target == "mac" && combinedHost?.needsMac == true
          && foldedMap["ios-app"]?.target == "mac"
          && preservedAutoMap["mac-app"]?.mode == "auto" && preservedAutoMap["mac-app"]?.target == "mac" && preservedAutoMap["mac-app"]?.needsMac == true
          && downgradedMap["ios-app"]?.target == "server" && downgradedMap["acme/ios-app"]?.target == "server" && downgradedMap["acme/ios-app"]?.needsMac == true
          && savedOnlyHost == "local")

    // Verify switchProject clears docked attachments, tracks clearing per host (slow old host never blocks new host),
    // keeps serverConnected separate from local connected, and preserves DWIM toast runHost across switches.
    var oldNewFinish: ((Int32) -> Void)?
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py new") && h == "devbox" { oldNewFinish = onExit; return Process() }
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    sshLog.removeAll()
    responder = { r, _, _ in
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"Running on Mac"}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["w1"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    let swC = Core(session: 9)
    var undocked = [String]()
    swC.unattach = { undocked.append($0) }
    swC.attached = [Attached(id: "old-ws", label: "old-ws", color: .gray, mrs: 1, text: "old ctx", sent: true)]
    swC.serverConnected = false
    swC.syncChatHost("devbox")
    let offlineOnSrv = !swC.connected
    swC.msgs.append(Msg(.you, "old server msg"))
    swC.context = 5000; swC.window = 200000
    swC.show(DwimToast(text: "Parked w1", undo: "u-srv", runHost: "devbox"), for: nil)
    swC.switchProject(to: "local", label: "iOS")
    let newCalls = sshLog.filter { $0.remote.contains("chat.py new") }
    let switchedClean = swC.chatHost == "local" && swC.context == 0 && swC.window == 0
        && swC.attached.isEmpty && undocked == ["old-ws"]
        && swC.connected && swC.clearing == 0
        && swC.msgs.count == 1 && swC.msgs[0].text == "Switched to iOS on this Mac. New conversation."
        && newCalls.map(\.host) == ["devbox", "local"]
    sshLog.removeAll()
    swC.send("build ios app")
    let sentOnLocalWhileOldHung = sshLog.contains { $0.remote.contains("chat.py send") && $0.host == "local" }
    swC.undoToast()
    let undoHitOldHost = sshLog.contains { $0.remote.contains("dwim.py undo") && $0.host == "devbox" }
    oldNewFinish?(0)
    check("project host: switchProject clears attachments, doesn't block on old host, keeps connected accurate, and preserves DWIM undo host",
          offlineOnSrv && switchedClean && sentOnLocalWhileOldHung && undoHitOldHost)

    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    responder = { r, _, _ in
        if r.contains("task 'host-set'") { return ([#"{"repo":"widgets","mode":"mac","target":"mac","needs_mac":false,"reason":"","options":{"host":"mac"},"source":"yours"}"#], 0) }
        return ([], 0)
    }
    rs.repo = "widgets"
    rs.setHost("mac")
    check("project host: RulesStore.setHost persists mode and updates repoHostTarget",
          rs.repoHostMode == "mac" && rs.repoHostTarget == "mac" && rs.repoHosts["widgets"]?.target == "mac")

    // 13. Pane recorder tmux hooks & quoting
    let hooks = App.paneRecorderHooks()
    check("app: paneRecorderHooks emits idempotent after-new-session and client-attached pipe-pane hooks",
          hooks.count == 2
          && hooks[0].contains("after-new-session[1]")
          && hooks[1].contains("client-attached[1]")
          && hooks.allSatisfy { $0.contains("#{pane_pipe}") && $0.contains("pane_log.py") && $0.contains("pipe-pane -O") }
          && App.tmuxQuote(#"a"b\c$HOME"#) == #""a\"b\\c\$HOME""#
          && App.tmuxFormatEscape("dir#1/file#2") == "dir##1/file##2")
    let attach = delegate.paneCmd(session: "mc-agent", cwd: "/w/agent", on: "local")
    check("pane: a live agent session attaches read-write, with our tmux options, outside an inherited tmux client",
          attach.contains("unset TMUX; printf") && attach.contains("new-session -A -s 'mc-agent'")
          && attach.contains("set -g status off") && !attach.contains("attach -r"))
    check("pane: a plain shell cds itself into the folder, as tmux skips -c once its server's own cwd is gone",
          attach.hasSuffix(" /bin/sh -c " + shellQuote("cd '") + "\"$q\"" + shellQuote("' || cd; ") + shellQuote("exec $SHELL -l"))
          && attach.contains(#"q=$(printf %s "$PWD" | sed "s/'/'\\\\''/g" && printf x); q=${q%x}; h=$(printf %s "$f" | sed "s/'/'\\\\''/g" && printf x); h=${h%x}; "#))
    do {  // tmux runs a lone command string through $SHELL -c, separate words itself: a stand-in tmux does the same, for a
          // stand-in xonsh that refuses every -c, as the real one does a POSIX line
        let dir = NSTemporaryDirectory() + "gl-xonsh-\(getpid())", work = dir + "/it's work", fm = FileManager.default
        let script = { (name: String, body: String) in
            try? "#!/bin/sh\n\(body)\n".write(toFile: "\(dir)/\(name)", atomically: true, encoding: .utf8)
            try? fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: "\(dir)/\(name)")
        }
        for d in [work, dir + "/tmp"] { try? fm.createDirectory(atPath: d, withIntermediateDirectories: true) }
        defer { try? fm.removeItem(atPath: dir) }
        script("xonsh", "[ \"$1\" = -l ] || { echo SyntaxError; exit 1; }; echo \"login shell in $PWD\"")
        script("tmux", #"for a; do [ "$a" != has-session ] || exit 1; done; while [ "$1" != new-session ]; do [ $# != 0 ] || exit 0; shift; done; shift; "#
            + #"while :; do case "$1" in -A) shift;; -s|-c|-e) shift 2;; *) break;; esac; done; "#
            + #"cd /; if [ $# = 1 ]; then exec "$SHELL" -c "$1"; else exec "$@"; fi"#)
        let pane = { (run: String) in
            Subprocess.runBounded(exe: "/usr/bin/env",
                args: ["-i", "SHELL=\(dir)/xonsh", "PATH=\(dir):/usr/bin:/bin", "HOME=\(dir)", "TMPDIR=\(dir)/tmp", "GREENLIGHT_NO_MICROTICK=1", "/bin/sh", "-c",
                       delegate.paneCmd(session: "mc-xonsh", cwd: work, on: "local", run: run).replacingOccurrences(of: App.fastPathPrefix, with: "")], timeout: 30)
        }
        let plain = pane(""), ran = pane("echo \"brief ran\"")
        check("pane: with xonsh as the login shell, tmux's pane command opens it in the folder, runs the brief and leaves no temp file",
              plain.exitCode == 0 && plain.stdout.contains("login shell in ") && plain.stdout.contains("/it's work")
              && ran.exitCode == 0 && ran.stdout.contains("brief ran") && ran.stdout.contains("/it's work")
              && !(plain.stdout + ran.stdout).contains("SyntaxError")
              && (try? fm.contentsOfDirectory(atPath: dir + "/tmp")) == [])
    }
    do {  // a login shell that isn't POSIX (or is empty) still runs paneCmd's plain-shell command (goNoTmux) cleanly
        let runNoTmux = delegate.paneCmd(session: "mc-odd", cwd: NSTemporaryDirectory(), on: "local", run: "X='a b'; echo \"got $X $GREENLIGHT_SESSION\" 2>/dev/null")
            .replacingOccurrences(of: App.fastPathPrefix, with: "")
        let runWith = { (shell: String) in
            Subprocess.runBounded(exe: "/usr/bin/env",
                args: ["-i", "SHELL=\(shell)", "PATH=/usr/bin:/bin", "HOME=\(NSTemporaryDirectory())", "TMPDIR=\(NSTemporaryDirectory())", "/bin/sh", "-c", runNoTmux], timeout: 10)
        }
        let tcshPane = runWith("/bin/tcsh"), emptyPane = runWith("")
        check("pane: a tcsh or empty-SHELL pane runs paneCmd's agent command via goNoTmux and exits 0",
              tcshPane.exitCode == 0 && tcshPane.stdout.contains("got a b mc-odd")
              && emptyPane.exitCode == 0 && emptyPane.stdout.contains("got a b mc-odd"))
        // oh-my-zsh's "Would you like to update?" is off for the run, and asked as usual in the shell you get after it
        let go = App.goCmd("$1") + shellQuote("echo \"run=$DISABLE_AUTO_UPDATE.\"")
        let quiet = Subprocess.runBounded(exe: "/usr/bin/env",
            args: ["-i", "SHELL=/bin/bash", "PATH=/usr/bin:/bin", "HOME=\(NSTemporaryDirectory())", "/bin/sh", "-c", go],
            stdin: "echo \"after=$DISABLE_AUTO_UPDATE.\"\n", timeout: 10).stdout
        check("pane: a login shell runs the agent with DISABLE_AUTO_UPDATE set, and the shell after it without", quiet.contains("run=true.") && quiet.contains("after=."))
    }
    let beside = delegate.paneCmd(session: "mc-new", cwd: "/w/agent", on: "local", from: "mc-src")
    let ask = beside.range(of: "d=$(\(App.tmux) display-message -p -t '=mc-src:' '#{pane_current_path}' 2>/dev/null && printf x)")
    let guardAt = beside.range(of: "tmux_server.py ensure"), startAt = beside.range(of: "unset TMUX; printf")
    check("pane: a new tab or split beside a pane (from) asks tmux for that pane's folder past ensure's guard (a deaf server is never asked), before tmux starts; a bad name asks nothing",
          ask != nil && guardAt != nil && startAt != nil && guardAt!.upperBound < ask!.lowerBound && ask!.upperBound <= startAt!.lowerBound
          && beside.components(separatedBy: "display-message").count == 2 && !attach.contains("display-message")
          && App.inheritCd(from: "") == "" && App.inheritCd(from: "x; rm -rf ~") == "" && App.inheritCd(from: "mc-a b") == "")
    check("pane: closing a tab ends its own tmux session, never an agent's it attached (keep) nor one another pane shows",
          App.closeEnds(["cmd": "close"], session: "mc-shell", held: { _ in false })
          && !App.closeEnds(["cmd": "close", "keep": true], session: "mc-agent", held: { _ in false })
          && !App.closeEnds(["cmd": "close"], session: "mc-agent", held: { _ in true })
          && !App.closeEnds(["cmd": "close"], session: nil, held: { _ in false }))
    let layout = #"{"cur":0,"tabs":[{"ws":"/w/a","tree":{"col":true,"flex":["1","1"],"kids":[{"s":"mc-a1"},{"s":"mc-agent","keep":true}]}},{"ws":"@h:/w/b","tree":{"s":"mc-b"}},{"ws":"/w/c"}]}"#
    let panes = App.layoutPanes(Data(layout.utf8)).map { "\($0["session"] ?? "")|\($0["ws"] ?? "")|\($0["keep"] ?? "")" }
    check("pane: a saved layout (an L1 Basement a relaunch never made again) lists each pane's session, its tab's worktree and keep, as closeAll would",
          panes == ["mc-a1|/w/a|false", "mc-agent|/w/a|true", "mc-b|@h:/w/b|false"]
          && App.layoutPanes(nil).isEmpty && App.layoutPanes(Data("[]".utf8)).isEmpty && App.layoutPanes(Data("{\"tabs\":7}".utf8)).isEmpty)

    // paneCmd's long run, for real: a login shell, then tmux where it's on PATH (else that shell), evals it byte for byte past tmux's
    // 16 KB command line, prints runMark and leaves no temp file; onto the live session again it saves nothing. Its own tmux socket,
    // no pane recorder (its hooks name the real socket and home), killed after through a login shell as the pane found tmux.
    // paneCmd puts its file in $TMPDIR, or /tmp: here the check's own, so another run's or the app's files never count. The
    // pane's interactive zsh reads an empty ZDOTDIR (a $SHELL that isn't zsh still reads its own rc), not the runner's dotfiles: on the CI Mac oh-my-zsh's due update
    // (prompt mode) took its lock and waited on "update? [Y/n]" in the pane's silent tty, so the run never ran (2026-12-10).
    do {
        let dir = NSTemporaryDirectory() + "gl-unit-run-\(getpid())-it's-#H", out = dir + "/got", tmp = dir + "/tmp", zdot = dir + "/zdot"  // the pane's own cd must escape the quote, and tmux's -c the #
        let sock = "tmux -L \(shellQuote("gl-unit-run-\(getpid())")) -f /dev/null"
        let login = { (cmd: String) -> Int32 in
            let p = Process(); p.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh")
            p.arguments = ["-lc", cmd]; p.standardInput = FileHandle.nullDevice; p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice
            do { try p.run() } catch { return -1 }
            let until = Date() + 10
            while p.isRunning && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            if p.isRunning { p.terminate(); return -1 }  // a wedged tmux or rc: fail the check, don't hang the suite
            return p.terminationStatus
        }
        _ = login("\(sock) kill-server 2>/dev/null"); try? FileManager.default.removeItem(atPath: dir)  // a killed earlier run with this pid
        for d in [tmp, zdot] { try? FileManager.default.createDirectory(atPath: d, withIntermediateDirectories: true) }
        FileManager.default.createFile(atPath: zdot + "/.zshrc", contents: Data())  // none at all: zsh's new-user menu waits on a key
        let prompt = String(repeating: "it's \"q\" $HOME `x` \\ #S #{session_name} → ;\n\t", count: 400)
        let run = "printf %s \(shellQuote(prompt)) > \(shellQuote(out))", mark = "\u{1b}]6973;greenlight-run\u{07}"
        let leftovers = { (try? FileManager.default.contentsOfDirectory(atPath: tmp))?.filter { $0.hasPrefix("greenlight-run.") }.count ?? 0 }
        let hasTmux = login("command -v tmux") == 0
        let full = delegate.paneCmd(session: "gl-unit-run", cwd: dir, on: "local", run: run)
        let bare = full.replacingOccurrences(of: " \\; " + App.paneRecorderHooks().joined(separator: " \\; "), with: "").replacingOccurrences(of: App.tmux, with: sock)
        let cmd = "export TMPDIR=\(shellQuote(tmp)) ZDOTDIR=\(shellQuote(zdot)); " + bare  // this sh (its mktemp), tmux's server and every zsh it starts inherit both
        let hermetic = !bare.contains("pane_log.py") && !bare.contains(App.tmux) && bare.count < full.count  // else it runs nothing
        check("pane: the long-run check's command has its own tmux socket and no pane recorder", hermetic)
        func launch(until done: @escaping (String) -> Bool) -> String {
            let p = Pty(); var shown = Data()
            p.onOutput = { shown.append($0) }
            p.start(cols: 80, rows: 24, cmd: cmd)
            let until = Date() + 15
            while !done(String(decoding: shown, as: UTF8.self)) && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.5)
            p.stop(); return String(decoding: shown, as: UTF8.self)
        }
        let tmuxMark = "\u{1b}]6973;greenlight-tmux\u{07}"
        let first = hermetic ? launch { _ in FileManager.default.fileExists(atPath: out) } : "", got = try? String(contentsOfFile: out, encoding: .utf8)
        let viaTmux = first.contains(tmuxMark)
        check("pane: a long run reaches its shell whole (\(prompt.utf8.count) bytes, \(viaTmux ? "via tmux" : "no tmux")), runMark printed, no temp file left",
              hermetic && viaTmux == hasTmux && got == prompt && first.contains(mark) && leftovers() == 0)
        if viaTmux {
            try? FileManager.default.removeItem(atPath: out)
            let again = launch { $0.contains(tmuxMark) }  // tmux, not this shell, has it: a broken live branch would exec the brief here
            check("pane: a run onto its live session (a reconnect that raced the mark) is marked, not run again, and saves no file",
                  again.contains(mark) && again.contains(tmuxMark) && !FileManager.default.fileExists(atPath: out) && leftovers() == 0)
            _ = login("\(sock) display-message -p -t '=gl-unit-run:' '#{pane_start_path}' > \(shellQuote(dir + "/start"))")
            let start = (try? String(contentsOfFile: dir + "/start", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            check("pane: tmux takes a # in the folder's name as it is, never as a format to expand (got \((start as NSString).lastPathComponent))", start.hasSuffix("-it's-#H"))
            // the server this pane started has tmux_server.NOFILE open files, not the app's 256 (it never lowers a higher one)
            _ = login("\(sock) run-shell 'ulimit -n' > \(shellQuote(dir + "/lim"))")
            let lim = (try? String(contentsOfFile: dir + "/lim", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            check("pane: the tmux server a pane starts gets at least 8192 open files (got \(lim))", lim == "unlimited" || (Int(lim) ?? 0) >= 8192)
            // ⌘T / ⌘D beside a pane that cd'd away: the new shell starts in that pane's live folder; an unknown session, the workspace's
            let deep = dir + "/deep"; try? FileManager.default.createDirectory(atPath: deep, withIntermediateDirectories: true)
            _ = login("\(sock) new-session -d -s mc-unit-src -c \(shellQuote(App.tmuxFormatEscape(deep)))")
            let at = { (from: String) -> String in
                _ = login("cd \(shellQuote(dir)); " + App.inheritCd(from: from).replacingOccurrences(of: App.tmux, with: sock) + "pwd > \(shellQuote(dir + "/at"))")
                return (try? String(contentsOfFile: dir + "/at", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            }
            let inherited = at("mc-unit-src"), fallback = at("mc-unit-gone")
            check("pane: beside a pane in another folder the new shell starts there (\(inherited)); beside a session this host lacks, in the workspace's (\(fallback))",
                  inherited.hasSuffix("/gl-unit-run-\(getpid())-it's-#H/deep") && fallback.hasSuffix("/gl-unit-run-\(getpid())-it's-#H"))
            let lineDir = dir + "/line\n"; try? FileManager.default.createDirectory(atPath: lineDir, withIntermediateDirectories: true)
            _ = login("\(sock) new-session -d -s mc-unit-line -c \(shellQuote(App.tmuxFormatEscape(lineDir)))")
            _ = login("cd \(shellQuote(dir)); " + App.inheritCd(from: "mc-unit-line").replacingOccurrences(of: App.tmux, with: sock) + "pwd > \(shellQuote(dir + "/at"))")
            let rawAt = (try? String(contentsOfFile: dir + "/at", encoding: .utf8)) ?? ""
            check("pane: inherited live folder preserves a trailing newline", rawAt.hasSuffix("/line\n\n"))
            let lineOut = dir + "/line-got", lineRun = "pwd > \(shellQuote(lineOut))"
            let lineFull = delegate.paneCmd(session: "gl-unit-line", cwd: lineDir, on: "local", run: lineRun)
            let lineCmd = lineFull.replacingOccurrences(of: " \\; " + App.paneRecorderHooks().joined(separator: " \\; "), with: "").replacingOccurrences(of: App.tmux, with: sock)
            let p = Pty(); var lineShown = Data()
            p.onOutput = { lineShown.append($0) }
            p.start(cols: 80, rows: 24, cmd: lineCmd)
            let lineUntil = Date() + 15
            while !FileManager.default.fileExists(atPath: lineOut) && Date() < lineUntil { RunLoop.main.run(until: Date() + 0.05) }
            p.stop()
            let lineGot = (try? String(contentsOfFile: lineOut, encoding: .utf8)) ?? ""
            check("pane: a new shell preserves a folder ending in newline through its own cd", lineGot.hasSuffix("/line\n\n"))
        }
        // a fish login shell has no `$1`: the run goes through sh, and the pane still ends in the user's own shell
        if hermetic {
            _ = login("\(sock) kill-server 2>/dev/null"); try? FileManager.default.removeItem(atPath: out)
            let fish = dir + "/fish"
            try? "#!/bin/sh\ncase \"$1\" in -lic) echo no >&2; exit 2;; esac\nexec /bin/sh \"$@\"\n".write(toFile: fish, atomically: true, encoding: .utf8)
            try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fish)
            let p = Pty(); p.onOutput = { _ in }
            p.start(cols: 80, rows: 24, cmd: "export SHELL=\(shellQuote(fish)); " + cmd)
            let until = Date() + 15
            while !FileManager.default.fileExists(atPath: out) && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.5); p.stop()
            check("pane: a long run reaches a fish user's pane whole", (try? String(contentsOfFile: out, encoding: .utf8)) == prompt && leftovers() == 0)
            try? FileManager.default.removeItem(atPath: out)
        }
        _ = login("\(sock) kill-server 2>/dev/null")
        check("pane: the long-run check's tmux server is gone", [1, 127].contains(login("\(sock) has-session 2>/dev/null")))  // not -1: couldn't ask
        // ensure's rc 3 (a server holds the socket but doesn't answer): a plain shell that says why, and no tmux server started
        if hermetic && hasTmux {
            let deaf = cmd.replacingOccurrences(of: "\(pyCmd(on: "local"))/tmux_server.py ensure", with: "sh -c 'exit 3'")
            let p = Pty(); var shown = Data(); p.onOutput = { shown.append($0) }
            p.start(cols: 80, rows: 24, cmd: deaf)
            let text = { String(decoding: shown, as: UTF8.self) }, said = { text().contains("no second one was started") }, until = Date() + 15
            while !said() && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.5); p.stop()
            check("pane: a deaf tmux server (ensure rc 3) gets a plain shell that says why: no second server, no tmux or run mark, run not run",
                  deaf != cmd && said() && [1, 127].contains(login("\(sock) has-session 2>/dev/null"))
                  && !text().contains(tmuxMark) && !text().contains(mark) && !FileManager.default.fileExists(atPath: out) && leftovers() == 0)
            _ = login("\(sock) kill-server 2>/dev/null")
        }
        _ = login("rm -f \"${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/gl-unit-run-\(getpid())\"")  // then its socket, which tmux leaves
        try? FileManager.default.removeItem(atPath: dir)
    }

    // A Mac-side turn that died because greenlight's scripts aren't on the Mac says so; a server drop is still a drop.
    let missing = Core.lostText("local", localBackendMissing, server: "srv")
    let gone = Core.lostText("srv", 2, server: "srv"), allLocal = Core.lostText("local", 2, server: "local")
    check("project host: a Mac without greenlight's scripts gets the fix, not \"Lost the connection to this Mac\"",
          missing.contains("aren't on this Mac") && missing.contains("srv") && !missing.contains("Lost the connection")
          && gone == "Lost the connection to srv (exit 2)." && allLocal == "Lost the connection to this Mac (exit 2).")
    check("lostText: full disk, script tracebacks, and exit 255 causes (network/timeout/mux/auth/other/local) each get their own message",
          Core.lostText("srv", 1, stderrClass: "disk_full", server: "srv") == "srv's disk is full. Free some space and send again."
          && Core.lostText("local", 1, stderrClass: "disk_full", server: "local") == "This Mac's disk is full. Free some space and send again."
          && Core.lostText("srv", 1, stderrClass: "traceback", server: "srv") == "Greenlight's script failed on srv (exit 1)."
          && Core.lostText("local", 1, stderrClass: "traceback", server: "local") == "Greenlight's script failed on this Mac (exit 1)."
          && Core.lostText("srv", 255, stderrClass: "network", server: "srv") == "Lost the connection to srv (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "timeout", server: "srv") == "Connection to srv timed out (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "ssh_mux", server: "srv") == "The shared SSH connection to srv failed (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "auth", server: "srv") == "SSH authentication to srv failed (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "other", server: "srv") == "SSH to srv failed (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "none", server: "srv") == "SSH to srv failed (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "disk_full", server: "srv") == "SSH to srv failed (exit 255)."
          && Core.lostText("srv", 255, stderrClass: "traceback", server: "srv") == "SSH to srv failed (exit 255)."
          && Core.lostText("local", 255, stderrClass: "none", server: "local") == "Greenlight's script failed on this Mac (exit 255)."
          && Core.lostText("srv", 137, stderrClass: "none", server: "srv") == "Lost the connection to srv (exit 137).")
    do {  // #952 / #1127: Core.send classifies stderrTail from the executor into lostText
        final class ErrExec: RemoteExecutor {
            var next = RPCResult(stdout: "", stderrTail: "", exitCode: 0)
            @discardableResult
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                onFinish(RPCResult(stdout: "", exitCode: 0)); return Process()
            }
            @discardableResult
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                onFinish(next); return Process()
            }
        }
        let ex = ErrExec(), c = Core(session: -9052, executor: ex)
        defer {
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
        c.syncChatHost("srv")
        ex.next = RPCResult(stdout: "", stderrTail: "Traceback (most recent call last):\n  File \"scripts/chat_core/fast_entry.py\", line 230, in maybe_run_fast\nOSError: [Errno 28] No space left on device: '/tmp/turns/1.in'\n", exitCode: 1)
        c.send("hi")
        let fullMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Traceback (most recent call last):\nKeyError: 'boom'\n", exitCode: 1)
        c.send("hi again")
        let tbMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Connection reset by peer\n", exitCode: 255)
        c.send("once more")
        let dropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "mux_client_request_session: write packet: Broken pipe\n", exitCode: 255)
        c.send("mux fail")
        let muxMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Permission denied (publickey).\n", exitCode: 255)
        c.send("auth fail")
        let authMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Operation timed out\n", exitCode: 255)
        c.send("timeout fail")
        let timeoutMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Bad configuration option: bogus\n", exitCode: 255)
        c.send("other fail")
        let otherMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "", exitCode: 255)
        c.send("silent fail")
        let silentMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Unauthorized access is prohibited.\nConnection closed by remote host.\n", exitCode: 255)
        c.send("banner drop")
        let bannerDropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Authentication failed attempts are logged.\nConnection closed by remote host.\n", exitCode: 255)
        c.send("auth banner drop")
        let authBannerDropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "mux_client_request_session: write packet: Broken pipe\nShared connection to srv closed.\n", exitCode: 255)
        c.send("mux closed")
        let muxClosedMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Permission denied (password).\n", exitCode: 255)
        c.send("pw auth")
        let pwAuthMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Can't open user config file ~/.ssh/config: Permission denied\n", exitCode: 255)
        c.send("cfg perm")
        let cfgPermMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Control socket connect(/tmp/gl-login): Permission denied\n", exitCode: 255)
        c.send("mux perm")
        let muxPermMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Timeout, server srv not responding.\n", exitCode: 255)
        c.send("keepalive timeout")
        let keepaliveMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "user@jump: Permission denied (publickey).\nkex_exchange_identification: Connection closed by remote host\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy auth fail")
        let proxyAuthMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host jump port 22: Operation timed out\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy timeout fail")
        let proxyTimeoutMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "Connection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy silent drop")
        let proxyDropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: " \t\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy blank drop")
        let proxyBlankDropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "kex_exchange_identification: Connection closed by remote host\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy kex drop")
        let proxyKexDropMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "/bin/sh: 1: no-such-proxy: not found\nkex_exchange_identification: Connection closed by remote host\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy missing bin")
        let proxyMissingMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "proxy: failed to open tunnel\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy err")
        let proxyErrMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "command-line line 0: Bad configuration option: bogus\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy bad opt")
        let proxyBadOptMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "channel 0: open failed: administratively prohibited: open failed\nstdio forwarding failed\nkex_exchange_identification: Connection closed by remote host\nConnection closed by UNKNOWN port 65535\n", exitCode: 255)
        c.send("proxy forbidden fwd")
        let proxyForbidMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Network is down\n", exitCode: 255)
        c.send("net down")
        let netDownMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Software caused connection abort\n", exitCode: 255)
        c.send("conn abort")
        let connAbortMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Can't assign requested address\n", exitCode: 255)
        c.send("addr not avail mac")
        let addrMacMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Cannot assign requested address\n", exitCode: 255)
        c.send("addr not avail linux")
        let addrLinuxMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host srv port 22: Network dropped connection on reset\n", exitCode: 255)
        c.send("net reset")
        let netResetMsg = c.msgs.last?.text ?? ""
        c.syncChatHost("login.example.com")
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host login.example.com port 22: Connection refused\n", exitCode: 255)
        c.send("login host refused")
        let loginRefusedMsg = c.msgs.last?.text ?? ""
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host login.example.com port 22: Operation timed out\n", exitCode: 255)
        c.send("login host timeout")
        let loginTimeoutMsg = c.msgs.last?.text ?? ""
        c.syncChatHost("timeout.example.com")
        ex.next = RPCResult(stdout: "", stderrTail: "ssh: connect to host timeout.example.com port 22: Connection refused\n", exitCode: 255)
        c.send("timeout host refused")
        let timeoutHostRefusedMsg = c.msgs.last?.text ?? ""
        check("send: ENOSPC, traceback, and exit 255 stderr classes (network, mux, auth, timeout, other, empty, login/timeout hostnames, banners, proxy jumps) map accurately",
              fullMsg == "srv's disk is full. Free some space and send again."
              && tbMsg == "Greenlight's script failed on srv (exit 1)."
              && dropMsg == "Lost the connection to srv (exit 255)."
              && muxMsg == "The shared SSH connection to srv failed (exit 255)."
              && authMsg == "SSH authentication to srv failed (exit 255)."
              && timeoutMsg == "Connection to srv timed out (exit 255)."
              && otherMsg == "SSH to srv failed (exit 255)."
              && silentMsg == "SSH to srv failed (exit 255)."
              && bannerDropMsg == "Lost the connection to srv (exit 255)."
              && authBannerDropMsg == "Lost the connection to srv (exit 255)."
              && muxClosedMsg == "The shared SSH connection to srv failed (exit 255)."
              && pwAuthMsg == "SSH authentication to srv failed (exit 255)."
              && cfgPermMsg == "SSH to srv failed (exit 255)."
              && muxPermMsg == "The shared SSH connection to srv failed (exit 255)."
              && keepaliveMsg == "Connection to srv timed out (exit 255)."
              && proxyAuthMsg == "SSH authentication to srv failed (exit 255)."
              && proxyTimeoutMsg == "Connection to srv timed out (exit 255)."
              && proxyDropMsg == "Lost the connection to srv (exit 255)."
              && proxyBlankDropMsg == "Lost the connection to srv (exit 255)."
              && proxyKexDropMsg == "Lost the connection to srv (exit 255)."
              && proxyMissingMsg == "SSH to srv failed (exit 255)."
              && proxyErrMsg == "SSH to srv failed (exit 255)."
              && proxyBadOptMsg == "SSH to srv failed (exit 255)."
              && proxyForbidMsg == "SSH to srv failed (exit 255)."
              && netDownMsg == "Lost the connection to srv (exit 255)."
              && connAbortMsg == "Lost the connection to srv (exit 255)."
              && addrMacMsg == "Lost the connection to srv (exit 255)."
              && addrLinuxMsg == "Lost the connection to srv (exit 255)."
              && netResetMsg == "Lost the connection to srv (exit 255)."
              && loginRefusedMsg == "Lost the connection to login.example.com (exit 255)."
              && loginTimeoutMsg == "Connection to login.example.com timed out (exit 255)."
              && timeoutHostRefusedMsg == "Lost the connection to timeout.example.com (exit 255).")
    }
    check("project host: tests never prefix Mac-side commands with a backend copy", localBackendPrefix(server: "srv").isEmpty)
    do {  // the copy itself: the server's login shell reads the line first, and tcsh stops at a `!` even inside quotes
        let code = NSTemporaryDirectory() + "gl-pack-it's!x-\(getpid())", fm = FileManager.default
        try? fm.createDirectory(atPath: code + "/scripts", withIntermediateDirectories: true)
        defer { try? fm.removeItem(atPath: code) }
        try? "x".write(toFile: code + "/scripts/chat.py", atomically: true, encoding: .utf8)
        let argv = localBackendPack(server: "srv", serverCode: code), line = argv.last ?? ""
        let shells = ["/bin/sh", "/bin/zsh", "/bin/tcsh", "/opt/homebrew/bin/fish"].filter { fm.isExecutableFile(atPath: $0) }
        check("project host: the backend copy reaches the server wrapped, so any login shell there packs the checkout",
              argv.first == "/usr/bin/ssh" && remoteShUnwrap(line)?.hasPrefix("tar -C ") == true
              && shells.allSatisfy {
                  Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "\"$0\" -c \"$1\" | tar -tzf -", $0, line], timeout: 10).stdout.contains("./scripts/chat.py")
              })
    }
    // resumeOf accepts a validated ASCII agent sessionId and rejects metacharacters, leading dashes, newlines, non-ASCII, or oversized tokens.
    let okRes = delegate.resumeOf(["harness": "claude", "sessionId": "0eb62452-d4f6-4e8d-a381-64ec2d0e3137", "bin": "/opt/bin/claude"])
    let badRes = delegate.resumeOf(["harness": "claude", "sessionId": "bad;whoami", "bin": "/bad/../bin"])
    let dashRes = delegate.resumeOf(["harness": "codex", "sessionId": "--evil"])
    let nlRes = delegate.resumeOf(["harness": "agy", "sessionId": "abc\n"])
    let uniRes = delegate.resumeOf(["harness": "claude", "sessionId": "aé"])
    let bigRes = delegate.resumeOf(["harness": "claude", "sessionId": String(repeating: "a", count: 129)])
    check("resumeOf: accepts safe ASCII sessionId and rejects shell/flag/newline/unicode/oversize injection",
          okRes["harness"] == "claude" && okRes["sessionId"] == "0eb62452-d4f6-4e8d-a381-64ec2d0e3137" && okRes["bin"] == "/opt/bin/claude"
          && badRes["sessionId"] == nil && badRes["bin"] == nil && dashRes["sessionId"] == nil
          && nlRes["sessionId"] == nil && uniRes["sessionId"] == nil && bigRes["sessionId"] == nil)

    let loginRes = delegate.resumeOf(["harness": "claude", "sessionId": "abc", "home": "/h/.claude-two"])
    let badLogin = delegate.resumeOf(["harness": "claude", "session": "mc-a1", "sessionId": "abc", "home": "/h/my dir"])
    check("resumeOf: a session's login directory goes along; one that can't be typed resumes nothing, only a live session attaches",
          loginRes["home"] == "/h/.claude-two" && loginRes["sessionId"] == "abc"
              && delegate.resumeOf(["harness": "claude", "sessionId": "abc", "home": "~"])["home"] == "~" && badLogin == ["session": "mc-a1"])

    // 10. Chief approvals: lifecycle, queue hold, TTL expiry, harness switch, voiceNote, and deny persistence
    do {
        let ac = Core(session: -9099)
        defer {
            try? FileManager.default.removeItem(at: ac.transcriptFile)
            try? FileManager.default.removeItem(at: ac.questionsURL)
        }
        ac.model = "claude-opus-5-5"
        var approveCalls: [(remote: String, stdin: String)] = []
        var watchCalls = 0
        responder = { r, _, stdin in
            if r.contains("autonomy.py gate") { return ([#"{"ok": true}"#], 0) }
            if r.contains("chat.py send") && stdin.contains("Greenlight's watch") {
                watchCalls += 1
                return ([#"{"e":"done","ok":true,"text":"(nothing)"}"#], 0)
            }
            if r.contains("chat.py send") {
                approveCalls.append((r, stdin))
                if stdin.contains("trigger denial") {
                    ac.queue.append(Core.Queued(text: "queued follow-up"))
                    return ([#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","what":"orca host list"}]}"#,
                             #"{"e":"done","ok":true,"text":"Needs approval."}"#], 0)
                }
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        // Denial arrives: holds queued message and blocks watchTurn while pending
        ac.send("trigger denial")
        let pendingMsg = ac.msgs.last
        let heldQueue = ac.hasPendingApproval && pendingMsg?.approvals.count == 1 && pendingMsg?.approvalsAt != nil && ac.queue.count == 1
        ac.watched([["name": "ws-a", "state": "working"]])
        ac.watched([["name": "ws-a", "state": "needs", "why": "ci"]])
        let watchBlocked = watchCalls == 0
        // deny() ignores non-approval messages, persists "denied", records doneSince, and drains the held queue
        let plainMsg = Msg(.greenlight, "plain"); ac.deny(plainMsg)
        let ignoredPlain = plainMsg.decided == nil
        if let pm = pendingMsg { ac.deny(pm) }
        let savedData = try? Data(contentsOf: ac.transcriptFile)
        let savedMsgs = savedData.flatMap { try? JSONDecoder().decode([Msg.Saved].self, from: $0) } ?? []
        let deniedPersisted = pendingMsg?.decided == "denied" && savedMsgs.contains { $0.decided == "denied" }
            && ac.queue.isEmpty && approveCalls.last?.remote.contains("--done") == true
            && approveCalls.last?.remote.contains("Denied: orca host list") == true

        // approve() prepends voiceNote when voice.on is true and sends --approve
        approveCalls.removeAll()
        let vm = Msg(.greenlight, "needs"); vm.approvals = [Approval(id: "fedcba987654", tool: "Bash", what: "orca host list")]; vm.approvalsAt = Date()
        ac.msgs.append(vm); ac.voice.on = true; ac.voice.isLive = false
        ac.approve(vm)
        ac.voice.on = false
        let approvedVoice = vm.decided == "approved" && approveCalls.count == 1
            && approveCalls[0].remote.contains("--approve") && approveCalls[0].stdin.hasPrefix(voiceNote)

        // Switching away from Claude expires open approvals as expired_harness and blocks approve()
        approveCalls.removeAll()
        let hm = Msg(.greenlight, "needs"); hm.approvals = [Approval(id: "111122223333", tool: "Bash", what: "orca host list")]; hm.approvalsAt = Date()
        ac.msgs.append(hm)
        ac.model = "codex"
        let harnessExpired = hm.decided == "expired_harness" && !ac.hasPendingApproval
        let nonClaudeMsg = Msg(.greenlight, "needs"); nonClaudeMsg.approvals = hm.approvals; nonClaudeMsg.approvalsAt = Date()
        ac.msgs.append(nonClaudeMsg)
        ac.approve(nonClaudeMsg)
        let blockedNonClaude = nonClaudeMsg.decided == nil && approveCalls.isEmpty
        nonClaudeMsg.decided = "expired_harness"
        ac.model = "claude-opus-5-5"

        // send() expires open approval immediately as expired_replaced
        let rm = Msg(.greenlight, "needs"); rm.approvals = [Approval(id: "444455556666", tool: "Bash", what: "orca host list")]; rm.approvalsAt = Date()
        ac.msgs.append(rm)
        ac.send("supersede it")
        let replacedExpired = rm.decided == "expired_replaced"

        // TTL expiry (1h) transitions to expired_ttl, rejects approve(), and unblocks watchTurn()
        approveCalls.removeAll()
        let tm = Msg(.greenlight, "needs"); tm.approvals = [Approval(id: "777788889999", tool: "Bash", what: "orca host list")]
        tm.approvalsAt = Date().addingTimeInterval(-(Core.approvalTTL + 5))
        ac.msgs.append(tm)
        let ttlNotPending = !ac.hasPendingApproval
        ac.approve(tm)
        let ttlExpired = tm.decided == "expired_ttl" && approveCalls.isEmpty
        ac.watched([["name": "ws-b", "state": "needs", "why": "ci"]])
        let watchUnblocked = watchCalls >= 1

        check("core: approvals hold queue, persist deny, support voiceNote, expire on harness/send/TTL, and gate watchTurn",
              heldQueue && watchBlocked && ignoredPlain && deniedPersisted && approvedVoice
              && harnessExpired && blockedNonClaude && replacedExpired && ttlNotPending && ttlExpired && watchUnblocked)
    }

    // 10b. Chief approvals (#292): exec calls Greenlight runs (issuing harness, Always allow), blocked calls never hold the queue
    do {
        let ec = Core(session: -9098)
        defer {
            try? FileManager.default.removeItem(at: ec.transcriptFile)
            try? FileManager.default.removeItem(at: ec.questionsURL)
        }
        ec.model = "claude-opus-5-5"
        var calls: [(remote: String, stdin: String)] = []
        var capped = true
        responder = { r, _, stdin in
            if r.contains("chat.py send") {
                calls.append((r, stdin))
                if r.contains("--approve") {
                    if capped { return ([#"{"e":"done","ok":false,"text":"Usage limit"}"#], 0) }
                    return ([#"{"e":"approval_accepted"}"#, #"{"e":"done","ok":false,"text":"Provider failed after acceptance"}"#], 0)
                }
                if stdin.contains("fallback command") {
                    return ([#"{"e":"approval","engine":"agy","items":[{"id":"0123456789af","tool":"Bash","kind":"exec","what":"printf test"}]}"#,
                             #"{"e":"done","ok":false,"text":"Permission denied"}"#], 0)
                }
                if stdin.contains("compound") {
                    return ([#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","kind":"exec","what":"gh pr view 1 --json a,b | head","always":["Bash(gh pr view:*)","rm -rf"]},{"id":"0123456789ac","tool":"Write","kind":"blocked","what":"/etc/x"}]}"#,
                             #"{"e":"done","ok":true,"text":"blocked: gh pr view"}"#], 0)
                }
                if stdin.contains("only blocked") {
                    return ([#"{"e":"approval","items":[{"id":"0123456789ad","tool":"Write","kind":"blocked","what":"/etc/x"}]}"#,
                             #"{"e":"done","ok":true,"text":"blocked: Write"}"#], 0)
                }
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        ec.send("compound")
        let em = ec.msgs.last
        let parsed = em?.approvals.map(\.kind) == ["exec", "blocked"] && em?.approvals.first?.always == ["Bash(gh pr view:*)"]  // a non-Bash rule is dropped
            && em?.approvalsAt != nil && ec.hasPendingApproval
        let d = ec.decisions["approvals"] as? [[String: Any]] ?? []
        let dcalls = d.first?["calls"] as? [[String: Any]] ?? []
        let payload = dcalls.map { $0["kind"] as? String ?? "" } == ["exec", "blocked"] && (dcalls.first?["always"] as? [String]) == ["Bash(gh pr view:*)"]
        // The issuer can accept the same card after a switch or a quota rejection.
        ec.model = "codex"
        calls.removeAll()
        if let em { ec.decideApproval(em.id.uuidString, approve: true, always: true) }
        let survives = em?.decided == nil && em.map(ec.canApprove) == false && calls.isEmpty && ec.hasPendingApproval
        ec.model = "claude-opus-5-5"
        if let em { ec.approve(em, always: true) }
        check("core: a refused approval stays pending without claiming success",
              calls.count == 1 && em?.decided == nil && ec.hasPendingApproval && !ec.msgs.contains { $0.text.hasPrefix("Always allowed:") })
        capped = false
        calls.removeAll()
        if let em { ec.decideApproval(em.id.uuidString, approve: true, always: true) }
        let always = em?.decided == "always" && calls.count == 1 && calls[0].remote.contains("--approve") && calls[0].remote.contains("0123456789ab") && calls[0].remote.hasSuffix(" --always")
            && !calls[0].remote.contains("0123456789ac") && ec.msgs.contains { $0.role == .you && $0.text.hasPrefix("Always allowed: gh pr view") }
        ec.send("fallback command")
        let fallback = ec.msgs.last
        let held = fallback?.decided == nil && ec.hasPendingApproval && fallback.map(ec.canApprove) == false
        ec.model = "agy"
        check("core: fallback card waits for its provider", held && fallback.map(ec.canApprove) == true)
        if let fallback { ec.deny(fallback) }
        let mixed = Msg(.greenlight, "Claude fallback")
        mixed.approvals = [Approval(id: "0123456789ab", tool: "Read", what: "README.md", engine: "claude"),
                           Approval(id: "0123456789ac", tool: "Bash", what: "printf test", kind: "exec", engine: "claude")]
        ec.msgs.append(mixed)
        ec.model = "claude-opus-5-5"
        check("core: switching to Claude preserves fallback rules and commands", mixed.decided == nil && ec.canApprove(mixed))
        ec.deny(mixed)
        // a reply whose every call is blocked is answered at once: nothing to approve, nothing held
        ec.send("only blocked")
        let bm = ec.msgs.last
        let blocked = bm?.decided == "blocked" && !ec.hasPendingApproval && bm.map(ec.canApprove) == false
        // a plain approve sends no --always
        let pm = Msg(.greenlight, "needs"); pm.approvals = [Approval(id: "aaaabbbbcccc", tool: "Bash", what: "ls /x", kind: "exec", always: ["Bash(ls:*)"])]; pm.approvalsAt = Date()
        ec.msgs.append(pm); calls.removeAll()
        ec.approve(pm)
        let plain = pm.decided == "approved" && calls.count == 1 && !calls[0].remote.contains("--always")
        // a saved exec approval round-trips through the transcript
        let back = (try? JSONEncoder().encode(pm.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
        let roundTrip = back?.approvals.first?.kind == "exec" && back?.approvals.first?.always == ["Bash(ls:*)"]
        check("core: exec approvals run only on the issuer, Always allow sends --always, blocked calls never hold the queue (#292)",
              parsed && payload && survives && always && blocked && plain && roundTrip)
    }

    do {
        let slow = Pty()
        var output = Data()
        slow.onOutput = { output.append($0) }
        slow.start(cols: 80, rows: 24, cmd: "stty raw -echo && echo READY && sleep 3 && head -c 131073 | wc -c")
        let deadline = Date() + 10
        func received(_ text: String) -> Bool {
            while !String(decoding: output, as: UTF8.self).contains(text) && Date() < deadline {
                RunLoop.main.run(until: Date() + 0.05)
            }
            return String(decoding: output, as: UTF8.self).contains(text)
        }
        if received("READY") {
            slow.write(String(repeating: "x", count: 131072))
            slow.write("y")
        }
        check("pty: a paused reader receives the paste tail and next key", received("131073"))
        slow.stop()
    }

    do {  // a paused pane's output waits in the terminal, and all of it comes after; letting go of a paused one doesn't crash
        let p = Pty(), stopped = Pty()
        var got = Data(), code: Int32?
        p.onOutput = { got.append($0) }; p.onExit = { code = $0 }
        func pump(_ secs: Double, until done: () -> Bool) { let end = Date() + secs; while !done(), Date() < end { RunLoop.main.run(until: Date() + 0.02) } }
        p.start(cols: 80, rows: 24, cmd: "stty raw && echo READY && read x; head -c 300000 /dev/zero | tr '\\0' z")
        pump(10) { String(decoding: got, as: UTF8.self).contains("READY") }
        p.pause(true); p.write("\n")
        pump(0.5) { false }
        let held = got.filter { $0 == 0x7A }.count
        p.pause(false)
        pump(10) { code != nil }
        check("pty: a paused pane sends nothing, and all of it once it goes on", held == 0 && got.filter { $0 == 0x7A }.count == 300_000 && code == 0)
        stopped.start(cols: 80, rows: 24, cmd: "sleep 30"); stopped.pause(true); stopped.stop()
        var droppedOut = Data()
        var dropped: Pty? = Pty(); dropped?.onOutput = { droppedOut.append($0) }
        dropped?.start(cols: 80, rows: 24, cmd: "echo READY; exec cat")
        pump(5) { String(decoding: droppedOut, as: UTF8.self).contains("READY") }
        let droppedPid = dropped?.pid ?? 0
        dropped?.pause(true); dropped = nil
        // Dropping a paused Pty cancels its read source and closes master, so `cat` gets EOF/EIO and exits.
        var reaped = false, st: Int32 = 0
        if droppedPid > 0 {
            pump(3) {
                let r = waitpid(droppedPid, &st, WNOHANG)
                if r == droppedPid || (r < 0 && errno == ECHILD) { reaped = true }
                return reaped
            }
            if !reaped { kill(droppedPid, SIGKILL); _ = waitpid(droppedPid, &st, 0) }
        }
        check("pty: dropping a paused pane cancels its read source and closes master", dropped == nil && droppedPid > 0 && reaped)
    }

    // 14. Fast terminal tab launch: direct Pty exec, SshMux socket/args, and paneLaunch (no outer login shells)
    do {
        let env = Pty.ptyEnv()
        check("pty: ptyEnv sets terminal defaults and standard PATH dirs without duplicates",
              env["TERM"] == "xterm-256color" && env["COLORTERM"] == "truecolor" && env["TERM_PROGRAM"] == "Greenlight"
              && (env["PATH"] ?? "").contains("/opt/homebrew/bin") && (env["PATH"] ?? "").contains("/usr/local/bin")
              && (env["LANG"] != nil || env["LC_ALL"] != nil || env["LC_CTYPE"] != nil))

        let p = Pty(); var out = Data()
        p.onOutput = { out.append($0) }
        p.start(cols: 80, rows: 24, exe: "/bin/echo", args: ["direct-pty-ok"])
        let until = Date() + 5
        while !String(decoding: out, as: UTF8.self).contains("direct-pty-ok") && Date() < until { RunLoop.main.run(until: Date() + 0.02) }
        p.stop()
        check("pty: start(exe:args:) runs binary directly on a PTY without a login shell",
              String(decoding: out, as: UTF8.self).contains("direct-pty-ok"))

        let longHost = String(repeating: "h", count: 60) + ".example.internal"
        let s1 = SshMux.socketPath(dir: "/tmp/gl-mux-501", pool: "rpc", host: longHost, devArgs: [], slotId: 1, pid: 99999)
        let s2 = SshMux.socketPath(dir: "/tmp/gl-mux-501", pool: "rpc", host: longHost, devArgs: [], slotId: 2, pid: 99999)
        let sDev = SshMux.socketPath(dir: "/tmp/gl-mux-501", pool: "rpc", host: longHost, devArgs: ["-o", "ProxyCommand=nc -U x"], slotId: 1, pid: 99999)
        let sTerm = SshMux.socketPath(dir: "/tmp/gl-mux-501", pool: "term", host: longHost, devArgs: [], slotId: 1, pid: 99999)
        let sRpc = SshMux.socketPath(dir: "/tmp/gl-mux-501", pool: "rpc", host: longHost, devArgs: [], slotId: 1, pid: 99999)
        check("sshMux: socketPath stays well under macOS 104-byte sun_path limit and isolates slots/devArgs/pools",
              s1.utf8.count < 80 && s1 != s2 && s1 != sDev && s1.hasSuffix(".sock")
              && sTerm != sRpc && sTerm.utf8.count < 80 && sRpc.utf8.count < 80)

        let mArgs = SshMux.masterArgs(host: "box", sockPath: s1, devArgs: ["-o", "ProxyCommand=nc -U x"])
        check("sshMux: masterArgs sets ControlPersist=no, BatchMode=yes, ClearAllForwardings=yes, keepalives",
              mArgs.contains("-M") && mArgs.contains("-N") && mArgs.contains(s1)
              && mArgs.contains("ControlPersist=no") && mArgs.contains("BatchMode=yes")
              && mArgs.contains("ClearAllForwardings=yes") && mArgs.contains("ServerAliveInterval=5")
              && mArgs.contains("ServerAliveCountMax=2") && Array(mArgs.suffix(2)) == ["--", "box"])

        let loc = delegate.paneLaunch(session: "mc-fast1", cwd: "/tmp", on: "local")
        check("paneLaunch: local pane runs /bin/sh -c with fastPathPrefix (no outer login shell)",
              loc.exe == "/bin/sh" && loc.args.first == "-c" && (loc.args.last ?? "").contains(App.fastPathPrefix))

        let mux = delegate.paneLaunch(session: "mc-fast2", cwd: "/w/a", on: "box", muxSocket: s1)
        check("paneLaunch: remote muxed pane runs /usr/bin/ssh directly over muxSocket with sh -c (no $SHELL -lc)",
              mux.exe == "/usr/bin/ssh" && mux.args.contains("-S") && mux.args.contains(s1)
              && mux.args.contains("ControlMaster=no") && mux.args.contains("ControlPersist=no")
              && (mux.args.last ?? "").hasPrefix("exec /bin/sh -c ") && !(mux.args.last ?? "").contains("$SHELL -lc"))

        // A host's login shell reads the whole line first: remoteShWrap keeps quotes, backslashes, ! and newlines out of it
        let odd = "a=1; printf '%s|' \"$a\" $((a+1)) 'it'\\''s' 'a\\\\b' 'x\\'", shells = ["/bin/sh", "/bin/zsh", "/bin/tcsh", "/opt/homebrew/bin/fish"].filter { FileManager.default.isExecutableFile(atPath: $0) }
        check("remoteShWrap: sh runs the command whatever the login shell (\(shells.count) here), and no backslash or newline reaches it",
              shells.allSatisfy { Subprocess.runBounded(exe: $0, args: ["-c", remoteShWrap(odd)], timeout: 10).stdout == "1|2|it's|a\\\\b|x\\|" }
              && [mux.args.last ?? "", remoteArgv("printf 'a\\n'", on: "box").1.last ?? ""].allSatisfy { $0.hasPrefix("exec /bin/sh -c '") && !$0.contains("\\") && !$0.contains("\n") })

        let dirLaunch = delegate.paneLaunch(session: "mc-fast3", cwd: "/w/a", on: "box", muxSocket: nil)
        check("paneLaunch: remote direct fallback uses ControlPath=none and exec /bin/sh -c",
              dirLaunch.exe == "/usr/bin/ssh" && dirLaunch.args.contains("ControlPath=none")
              && dirLaunch.args.contains("ControlMaster=no") && (dirLaunch.args.last ?? "").hasPrefix("exec /bin/sh -c "))

        let dArgs = SshMux.directArgs(host: "box", devArgs: ["-o", "ProxyCommand=nc -U x"], remoteCmd: "exec sh -c true")
        let ctIdx = dArgs.firstIndex(of: "ConnectTimeout=10")
        check("sshMux: directArgs bounds the connect at 10 s (not macOS's 75 s) and keeps -qt, keepalives and devArgs",
              dArgs.first == "-qt" && ctIdx != nil && ctIdx.map { dArgs[$0 - 1] == "-o" } == true
              && dArgs.contains("ServerAliveInterval=15") && dArgs.contains("ServerAliveCountMax=3")
              && dArgs.contains("ProxyCommand=nc -U x") && Array(dArgs.suffix(3)) == ["--", "box", "exec sh -c true"]
              && !dArgs.contains("BatchMode=yes"))

        let now = Date()
        check("termBridge: skipReason names why a pane opens without the bridge",
              TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: nil, now: now) == "no_bridge"
              && TermBridgePool.skipReason(exists: true, ready: false, cooldownUntil: nil, now: now) == "not_ready"
              && TermBridgePool.skipReason(exists: true, ready: true, cooldownUntil: nil, now: now) == "ready"
              && TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: now + 30, now: now) == "cooldown"
              && TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: now - 1, now: now) == "no_bridge"
              && TermBridgePool.skipReason(exists: true, ready: false, cooldownUntil: now + 30, now: now) == "not_ready"
              && delegate.termBridge.skipReason(on: "box") == "no_bridge")

        check("paneRecorderHooks: skips pipe-pane on gl-warm-* standby sessions until claimed",
              hooks.allSatisfy { $0.contains("gl-warm-*") })

        check("termBridge: hostKey normalizes local and remote hosts",
              TermBridgePool.hostKey("") == "local" && TermBridgePool.hostKey("local") == "local" && TermBridgePool.hostKey("box") == "box")
        check("termBridge: isBase64 accepts valid base64 and rejects empty strings and trailing newlines",
              TermBridgePool.isBase64("YWJjZA==") && !TermBridgePool.isBase64("")
              && !TermBridgePool.isBase64("YWJjZA==\n") && !TermBridgePool.isBase64("bad'quote"))
        do {  // a port tunnel is "open" only once its port answers here, however long ssh takes
            let fd = socket(AF_INET, SOCK_STREAM, 0); defer { close(fd) }
            var a = sockaddr_in(), len = socklen_t(MemoryLayout<sockaddr_in>.size)
            a.sin_len = UInt8(len); a.sin_family = sa_family_t(AF_INET); a.sin_addr.s_addr = inet_addr("127.0.0.1")
            _ = withUnsafeMutablePointer(to: &a) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, len); return getsockname(fd, $0, &len) } }
            let port = Int(UInt16(bigEndian: a.sin_port))
            var got: [String: Bool] = [:]
            waitForPort(port, every: 0.02, while: { true }) { got["late"] = $0 }
            waitForPort(port, tries: 2, every: 0.02, while: { true }) { got["never"] = $0 }
            waitForPort(port, every: 0.02, while: { false }) { got["dead"] = $0 }
            spin(until: { got["never"] != nil && got["dead"] != nil })
            RunLoop.main.run(until: Date() + 0.1)  // "late" keeps trying meanwhile
            let before = got
            listen(fd, 4)
            spin(until: { got["late"] != nil }, secs: 3)
            check("port tunnel: up only once the port answers; false when ssh ended or it never does",
                  before == ["never": false, "dead": false] && got["late"] == true)
            let own = { (s: String) -> String? in URL(string: s).flatMap(loopbackLink).map { "\($0.port) \($0.url.absoluteString)" } }
            check("loopbackLink: a link to the machine it was printed on, with its page kept; no other host, and no port this Mac won't forward",
                  own("http://localhost:5173/a?b=1#c") == "5173 http://localhost:5173/a?b=1#c"
                  && own("http://127.0.0.1:8000/") == "8000 http://127.0.0.1:8000/" && own("http://[::1]:3000/") == "3000 http://[::1]:3000/"
                  && own("https://0.0.0.0:8443/x") == "8443 https://localhost:8443/x" && own("http://[::]:4321/") == "4321 http://localhost:4321/"
                  && own("http://localhost/") == nil && own("http://localhost:80/") == nil
                  && own("http://localhost.example.com:5173/") == nil && own("https://example.com:5173/") == nil)
        }
        let sArgs = SshMux.slaveArgs(host: "box", sockPath: s1, devArgs: ["-o", "ProxyCommand=nc -U x"], remoteCmd: "exec sh -c true")
        check("sshMux: slaveArgs keeps devArgs and ServerAlive keepalives for direct-fallback safety",
              sArgs.contains("ProxyCommand=nc -U x") && sArgs.contains("ServerAliveInterval=15") && sArgs.contains("ServerAliveCountMax=3"))
        let spec = TermBridgePool.launchSpec(for: "box")
        check("termBridge: remote launchSpec runs term_bridge.py over non-PTY SSH with keepalives",
              spec?.exe == "/usr/bin/ssh" && (spec?.args.contains("-T") ?? false)
              && (spec?.args.contains("BatchMode=yes") ?? false) && (spec?.args.contains("ClearAllForwardings=yes") ?? false)
              && (spec?.args.contains("ServerAliveInterval=5") ?? false)
              && (remoteShUnwrap(spec?.args.last ?? "") ?? "").contains("term_bridge.py"))
    }

    // 15. Host resource metrics merge, parsing, Core sync, and level classification (#5)
    do {
        let srvMetric: [String: Any] = [
            "level": "warn", "reasons": ["ram"], "ts": 1730000001,
            "cpu": ["pct": 42.1, "load1": 3.2, "cores": 8, "level": "ok"],
            "mem": ["used_gb": 26.4, "total_gb": 32.0, "pct": 82.5, "level": "warn"],
            "swap": ["used_gb": 1.2, "total_gb": 8.0, "pct": 15.0, "level": "ok"],
            "disk": ["free_gb": 45.2, "total_gb": 500.0, "pct": 91.0, "level": "warn"],
        ]
        let macMetric: [String: Any] = [
            "level": "ok", "reasons": [String](), "ts": 1730000002,
            "cpu": ["load1": 1.5, "cores": 10, "level": "ok"],
            "mem": ["used_gb": 12.0, "total_gb": 32.0, "pct": 37.5, "level": "ok"],
            "disk": ["free_gb": 220.0, "total_gb": 500.0, "pct": 56.0, "level": "ok"],
        ]
        let mergedSnap = mergeSnapshots(
            ["ts": 10, "scanned": 10, "pucks": [[String: Any]](), "trees": [[String: Any]](), "hostMetrics": srvMetric],
            ["ts": 11, "scanned": 11, "pucks": [[String: Any]](), "trees": [[String: Any]](), "hostMetrics": macMetric],
            primaryHost: "devbox", secondaryHost: "local"
        )
        let snapMap = parseHostMetricsMap(mergedSnap?["hostMetrics"])
        let devSnap = hostMetricsEntry(in: snapMap, for: "devbox")
        let macSnap = hostMetricsEntry(in: snapMap, for: "")
        check("hostMetrics: mergeSnapshots combines primary and local metrics under host keys",
              devSnap?.level == .warn && devSnap?.reasons == ["ram"]
              && devSnap?.memSummary == "26.4 / 32.0 GB (83%)"
              && devSnap?.swapSummary == "1.2 / 8.0 GB (15%)"
              && devSnap?.diskSummary == "45.2 GB free / 500.0 GB (91%)"
              && devSnap?.reasonSummary == "High RAM"
              && macSnap?.level == .ok && macSnap?.cpu?.pct == nil && macSnap?.cpu?.load1 == 1.5
              && (macSnap?.cpuBarFraction ?? 0) > 0.14 && (macSnap?.cpuBarFraction ?? 1) < 0.16)

        mainC.updateHostMetrics(mergedSnap?["hostMetrics"])
        check("hostMetrics: Core.updateHostMetrics stores typed host snapshots",
              mainC.hostMetrics["devbox"]?.level == .warn && mainC.hostMetrics["local"]?.level == .ok)

        var srvTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": srvMetric]
        var locTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": macMetric]
        let pubMerged = treesToPublish(server: &srvTrees, local: &locTrees, merge: true, primaryHost: "devbox")
        let pubMap = parseHostMetricsMap(pubMerged?["hostMetrics"])
        check("hostMetrics: treesToPublish merges hostMetrics for multi-host payloads",
              pubMap["devbox"]?.level == .warn && pubMap["local"]?.level == .ok)

        var singleTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": macMetric]
        var noLocal: [String: Any]? = nil
        let pubSingle = treesToPublish(server: &singleTrees, local: &noLocal, merge: false, primaryHost: "local")
        check("hostMetrics: treesToPublish normalizes single-host payload under its host key",
              parseHostMetricsMap(pubSingle?["hostMetrics"])["local"]?.level == .ok)

        let critSnap = HostMetricsSnapshot(dict: [
            "level": "warn", "reasons": ["disk"], "ts": 100,
            "disk": ["free_gb": 1.2, "total_gb": 500.0, "pct": 99.8, "level": "critical"],
        ])
        check("hostMetrics: component critical elevates overall level and HostMetricsLevel orders ok < warn < critical",
              critSnap?.level == .critical && critSnap?.reasonSummary == "Critical: disk"
              && HostMetricsLevel.ok < HostMetricsLevel.warn && HostMetricsLevel.warn < HostMetricsLevel.critical)
    }

    // 16. Decision Queue (⌘⇧U): Core.decisions payload, decisionsKey stability, suggest/about forwarding, and decideApproval
    do {
        let dc = Core(session: -9098)
        defer {
            try? FileManager.default.removeItem(at: dc.transcriptFile)
            try? FileManager.default.removeItem(at: dc.questionsURL)
        }
        dc.model = "claude-opus-5-5"
        var dqCalls: [String] = []
        responder = { r, _, _ in
            if r.contains("chat.py send") {
                dqCalls.append(r)
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        let q1 = Question(text: "Deploy now?", options: ["Yes", "Hold"], ping: true, key: "ws-key",
                          suggest: Suggest(choice: "Yes", prob: 0.9, count: 10, agree: 9))
        var q2 = Question(text: "Already answered", options: ["Ok"], ping: true)
        q2.answer = "Ok"
        let q3 = Question(text: "Nightly summary", options: [], ping: true, ws: [])
        dc.questions = [q1, q2, q3]

        let openNilAt = Msg(.greenlight, "needs"); openNilAt.approvals = [Approval(id: "aaa111", tool: "Read", what: "README.md")]
        let stale = Msg(.greenlight, "old"); stale.approvals = [Approval(id: "bbb222", tool: "Bash", what: "rm -rf /tmp/x")]
        stale.approvalsAt = Date().addingTimeInterval(-(Core.approvalTTL + 10))
        let toDeny = Msg(.greenlight, "deny-me"); toDeny.approvals = [Approval(id: "ccc333", tool: "Bash", what: "git push")]
        toDeny.approvalsAt = Date()
        dc.msgs = [openNilAt, stale, toDeny]

        let d = dc.decisions
        let pings = d["pings"] as? [[String: Any]] ?? []
        let approvals = d["approvals"] as? [[String: Any]] ?? []
        let p1 = pings.first { ($0["id"] as? String) == q1.id.uuidString }
        let p1Suggest = p1?["suggest"] as? [String: Any]
        let key1 = dc.decisionsKey
        let key2 = dc.decisionsKey  // approvalsAt == nil must stay deterministic across ticks

        dc.decideApproval(stale.id.uuidString, approve: false)  // TTL-expired: marks expired_ttl, never denied
        let staleExpired = stale.decided == "expired_ttl"
        dc.decideApproval(toDeny.id.uuidString, approve: false)
        let deniedOk = toDeny.decided == "denied"
        dc.decideApproval(openNilAt.id.uuidString, approve: true)
        let approvedOk = openNilAt.decided == "approved" && dqCalls.contains { $0.contains("--approve") && $0.contains("aaa111") }
        dc.decideApproval(UUID().uuidString, approve: true)  // unknown id is a no-op

        check("core: decisions forwards waiting pings (with about/suggest), open approvals, stable decisionsKey, and decideApproval",
              pings.count == 2 && (p1?["ws"] as? [String]) == ["ws-key"]
              && (p1Suggest?["choice"] as? String) == "Yes" && (p1Suggest?["agree"] as? Int) == 9
              && approvals.count == 2 && (d["claude"] as? Bool) == true
              && !key1.isEmpty && key1 == key2 && staleExpired && deniedOk && approvedOk)
    }
    mainC.clear()
}

/// The app's refresh deletes finished workspaces: App.rescan() runs `cleanup.py apply --rescan` once its scan has exited 0,
/// never beside it (they'd race on a worktree) and never after a failed scan. Stubbed ssh only: nothing real runs.
func runRescanCleanupUnitTests(check: (String, Bool) -> Void) {
    let prev = sshOverride
    defer { sshOverride = prev; rescanCleanupStubbed = false }
    rescanCleanupStubbed = true
    var cmds = [String](), scanExit: ((Int32) -> Void)?
    sshOverride = { remote, _, _, _, onExit in
        cmds.append(remote)
        if remote.contains("greenlight.py scan") { scanExit = onExit } else { onExit(0) }
        return Process()
    }
    let cleanups = { cmds.filter { $0.contains("cleanup.py apply --rescan") }.count }
    delegate.rescan()
    let scanned = cmds.contains { $0.contains("greenlight.py scan") }, notBeside = cleanups() == 0
    scanExit?(0)
    spin { cleanups() == 1 }
    let ranAfter = cleanups() == 1 && cmds.last { $0.contains("cleanup.py") }?.hasSuffix(">/dev/null 2>&1") == true
    spin { !delegate.rescanning }
    cmds.removeAll(); scanExit = nil
    delegate.rescan()
    scanExit?(2)
    spin(until: { !delegate.rescanning }, secs: 2)
    spin(until: { false }, secs: 0.2)  // a cleanup would be queued on the main queue: give it the chance
    check("rescan: cleanup.py apply --rescan runs after a successful scan (not beside it: \(notBeside)), never after a failed one",
          scanned && notBeside && ranAfter && scanExit != nil && cleanups() == 0)
    // a test run (this process: selftest) whose ssh is overridden by something else, like --uitest's treesHold: no cleanup at all
    rescanCleanupStubbed = false
    cmds.removeAll(); scanExit = nil
    delegate.rescan()
    scanExit?(0)
    spin(until: { !delegate.rescanning }, secs: 2)
    spin(until: { false }, secs: 0.2)
    check("rescan: a test run never issues cleanup.py, even with an ssh override set (\(cmds.count) command(s))", scanExit != nil && cleanups() == 0)
}

/// A theme choice as drawn (§2.6): that theme with your Advanced colours, its title in your Text colour and the theme's UI
/// font. Nothing here calls applyTheme(), so a tile reading DS.palette shows none of them.
func runThemeChoiceRenderTests(check: (String, Bool) -> Void) {
    let keep = customColors
    defer { customColors = keep }
    let night = DSPalette.themes[1]
    /// A theme choice in a window of its own, off the screen's front.
    func host(_ t: DSTheme, dark: Bool, offscreen: Bool = false) -> (view: NSView, window: NSWindow) {
        let view = NSHostingView(rootView: SettingsChoice(title: t.name, selected: false, floor: "greenlight", dark: dark, theme: t) {})
        let style: NSWindow.StyleMask = offscreen ? [.borderless] : [.titled]
        let origin = offscreen ? NSPoint(x: -10000, y: -10000) : .zero
        let window = NSWindow(contentRect: NSRect(origin: origin, size: NSSize(width: 200, height: 180)),
                              styleMask: style, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.ignoresMouseEvents = true  // before ordering: a desktop runner's real pointer must never pre-hover the tile
        window.colorSpace = .sRGB  // not the display's own profile, which bends the colours read back (#833)
        window.collectionBehavior = [.canJoinAllSpaces, .ignoresCycle]
        window.contentView = view
        window.orderBack(nil)
        return (view, window)
    }
    /// The 104pt tile's pixels as sRGB triples, without the name under it (that is set in the theme's font too).
    func pixels(_ view: NSView, spinSecs: Double = 0.3) -> [[CGFloat]] {
        view.layoutSubtreeIfNeeded()
        spin(until: { false }, secs: spinSecs)
        guard let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return [] }
        view.cacheDisplay(in: view.bounds, to: rep)
        let scale = CGFloat(rep.pixelsHigh) / view.bounds.height, top = (view.bounds.height - view.fittingSize.height) / 2
        return (Int(top * scale)..<Int((top + 104) * scale)).flatMap { y in (0..<rep.pixelsWide).map { x in
            let c = rep.colorAt(x: x, y: y)?.usingColorSpace(.sRGB)
            return [c?.redComponent ?? 0, c?.greenComponent ?? 0, c?.blueComponent ?? 0]
        } }
    }
    func shot(_ t: DSTheme, dark: Bool) -> [[CGFloat]] {
        let (view, window) = host(t, dark: dark)
        defer { window.orderOut(nil) }
        return pixels(view)
    }
    func differ(_ a: [[CGFloat]], _ b: [[CGFloat]]) -> Int {
        a.isEmpty || a.count != b.count ? -1 : zip(a, b).filter { p, q in zip(p, q).contains { abs($0 - $1) > 0.15 } }.count
    }
    func magenta(_ px: [[CGFloat]]) -> Int { px.filter { $0[0] > 0.8 && $0[1] < 0.3 && $0[2] > 0.8 }.count }

    customColors = ["dark": ["canvas": "FF00FF"]]
    let canvas = shot(night, dark: true), canvasLight = shot(night, dark: false)
    check("theme choice render: your dark background fills the dark tile (\(magenta(canvas)) px), not the light one (\(magenta(canvasLight)))",
          magenta(canvas) > 500 && !canvasLight.isEmpty && magenta(canvasLight) == 0)

    customColors = [:]
    let plain = shot(night, dark: true)
    customColors = ["dark": ["fg": "FF00FF"]]
    let title = magenta(shot(night, dark: true))
    check("theme choice render: the window's title wears your Text colour (\(title) px)", title > 5 && magenta(plain) == 0)

    customColors = [:]
    let mono = DSTheme(id: night.id, name: night.name, palette: night.palette, contrast: night.contrast, graphite: night.graphite, mono: true)
    let again = differ(plain, shot(night, dark: true)), font = differ(plain, shot(mono, dark: true))
    check("theme choice render: a mono theme sets the title in its own font (\(font) px differ, \(again) between two alike)", again == 0 && font > 5)

    // The border under the pointer and the keys: the hosting view's own enter and exit events, as AppKit sends them for its
    // tracking area, and the control Tab lands on made first responder.
    // Ignore real mouse events before ordering and place off-screen so active pointer movement on a desktop Mac cannot cancel hover.
    let (view, window) = host(night, dark: true, offscreen: true)
    defer { window.orderOut(nil) }
    view.layoutSubtreeIfNeeded()
    view.updateTrackingAreas()
    spin(until: { !view.trackingAreas.isEmpty }, secs: 1.0)
    func pointer(_ type: NSEvent.EventType) {
        view.layoutSubtreeIfNeeded()
        if view.trackingAreas.isEmpty { view.updateTrackingAreas() }
        let at = type == .mouseEntered ? NSPoint(x: view.bounds.midX, y: view.bounds.midY) : NSPoint(x: -5, y: -5)
        let hoverAreas = view.trackingAreas.filter { $0.options.contains(.mouseEnteredAndExited) }
        let areas = hoverAreas.isEmpty ? Array(view.trackingAreas.prefix(1)) : hoverAreas
        for area in areas {
            guard let e = NSEvent.enterExitEvent(with: type, location: at, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                                 windowNumber: window.windowNumber, context: nil, eventNumber: 0,
                                                 trackingNumber: Int(bitPattern: Unmanaged.passUnretained(area).toOpaque()), userData: nil) else { continue }
            if type == .mouseEntered { view.mouseEntered(with: e) } else { view.mouseExited(with: e) }
        }
        if type == .mouseEntered,
           let move = NSEvent.mouseEvent(with: .mouseMoved, location: at, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                         windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 0, pressure: 0) {
            view.mouseMoved(with: move)
        }
    }
    pointer(.mouseExited)
    let rest = pixels(view), scale = Int(window.backingScaleFactor), rows = 104 * scale, width = max(1, rest.count / rows), corner = Int(DS.Radius.md * 1.5) * scale  // a continuous corner runs on past its radius
    /// The tile's pixels that aren't as at rest, once `done` says so (a loaded Mac draws late); nil when it couldn't be drawn.
    func lit(retrigger: (() -> Void)? = nil, until done: (Set<Int>) -> Bool) -> Set<Int>? {
        var out: Set<Int>?
        for attempt in 0..<15 {
            if attempt > 0 { retrigger?() }
            let now = pixels(view, spinSecs: attempt == 0 ? 0.1 : 0.3)
            // any difference at all: `line` and `edge` are neighbouring greys
            out = rest.isEmpty || now.count != rest.count ? nil : Set(rest.indices.filter { i in zip(rest[i], now[i]).contains { abs($0 - $1) > 0.01 } })
            if let out, done(out) { break }
        }
        return out
    }
    pointer(.mouseEntered)
    let border = lit(retrigger: { pointer(.mouseEntered) }) { !$0.isEmpty } ?? []
    // the 1pt line itself: all of its straight runs, and nothing else but the rounded corners
    let line = Set((0..<rest.count).filter { i in
        let x = min(i % width, width - 1 - i % width), y = min(i / width, rows - 1 - i / width)
        return (x < scale && y >= corner) || (y < scale && x >= corner)
    })
    let stray = border.subtracting(line).filter { i in min(i % width, width - 1 - i % width) >= corner || min(i / width, rows - 1 - i / width) >= corner }
    pointer(.mouseExited)
    let left = lit(retrigger: { pointer(.mouseExited) }) { $0.isEmpty }
    check("theme choice render: the pointer lights the tile's border (\(border.count) px, \(stray.count) off it) and leaving puts it back (\(left?.count ?? -1) px)",
          !line.isEmpty && line.isSubset(of: border) && stray.isEmpty && left?.isEmpty == true)
    let key = view.subviews.first { String(describing: type(of: $0)) == "KeyViewProxy" }
    let took = key.map { window.makeFirstResponder($0) } ?? false, focused = lit { line.isSubset(of: $0) } ?? []
    check("theme choice render: the keys on a tile light the same border (\(focused.count) px)", took && !line.isEmpty && line.isSubset(of: focused))
}

/// A pointer click still works when an accessibility modifier replaces the Button with an inert element.
func runSettingsChoiceAccessibilityTest(check: (String, Bool) -> Void) {
    NSApp.finishLaunching()  // --unittest bypasses app.run(). AppKit needs its accessibility server for the last check.
    let app = AXUIElementCreateApplication(getpid())
    let enhanced = "AXEnhancedUserInterface" as CFString
    AXUIElementSetAttributeValue(app, enhanced, kCFBooleanTrue)
    defer { AXUIElementSetAttributeValue(app, enhanced, kCFBooleanFalse) }
    var presses = 0
    let view = NSHostingView(rootView: SettingsChoice(title: "Dark", selected: false, floor: "greenlight", dark: true) {
        presses += 1
    })
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 200, height: 180), styleMask: [.titled], backing: .buffered, defer: false)
    window.contentView = view
    window.orderBack(nil)
    defer { window.orderOut(nil) }
    view.layoutSubtreeIfNeeded()
    func choice() -> AnyObject? {
        (view.accessibilityChildren() as? [AnyObject])?.first { $0.accessibilityLabel?() == "Dark" }
    }
    spin(until: { choice() != nil })
    let button = choice()
    check("Settings choice exposes a named button and activates through accessibility",
          button?.accessibilityRole?() == .button && button?.accessibilityPerformPress?() == true && presses == 1)

    // Real rendered MDText view: brief ATX headings must render their titles with zero literal "###" syntax.
    let mdSample = "**Morning brief**\n\n### Overnight\n1 merged.\n\n### Waiting on you\n1. **acme/api#99** — Merge?"
    let mdView = NSHostingView(rootView: MDText(text: mdSample).frame(width: 360))
    let mdWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 260), styleMask: [.titled], backing: .buffered, defer: false)
    mdWin.contentView = mdView
    mdWin.orderBack(nil)
    defer { mdWin.orderOut(nil) }
    mdView.layoutSubtreeIfNeeded()
    let valueSel = NSSelectorFromString("accessibilityValue")
    func renderedStrings(_ node: AnyObject) -> [String] {
        var out: [String] = []
        if let st = node as? NSAccessibilityStaticText, let v = st.accessibilityValue(), !v.isEmpty {
            out.append(v)
        } else if let obj = node as? NSObject, obj.responds(to: valueSel),
                  let v = obj.perform(valueSel)?.takeUnretainedValue() as? String, !v.isEmpty {
            out.append(v)
        }
        if let l = node.accessibilityLabel?(), !l.isEmpty { out.append(l) }
        if let t = node.accessibilityTitle?(), !t.isEmpty { out.append(t) }
        for child in (node.accessibilityChildren?() as? [AnyObject]) ?? [] {
            out.append(contentsOf: renderedStrings(child))
        }
        return out
    }
    spin(until: { renderedStrings(mdView).contains(where: { $0.contains("Overnight") }) })
    let mdTexts = renderedStrings(mdView)
    let joined = mdTexts.joined(separator: "\n")
    check("MDText renders ATX headings in Center chat without literal ### syntax",
          joined.contains("Morning brief") && joined.contains("Overnight") && joined.contains("Waiting on you")
          && joined.contains("acme/api#99") && !joined.contains("###"))
}

/// Use real pipes, exit codes and stream framing without relying on a signed-in CLI.
func runDesktopAnswerTests(check: (String, Bool) -> Void) {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let saved = ["claudeBin", "codexBin", "agyBin"].map { ($0, ud.object(forKey: $0)) }
    defer {
        try? FileManager.default.removeItem(at: dir)
        for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } }
    }
    do {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        let app = App()
        let codex = ModelFallback(harness: "codex", model: "codex", effort: "low")
        let agy = ModelFallback(harness: "agy", model: "agy", effort: "low")
        func install(_ name: String, _ body: String) throws {
            let url = dir.appendingPathComponent(name)
            try ("#!/bin/bash\nset -euo pipefail\ncat >/dev/null\n" + body).write(to: url, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
            ud.set(url.path, forKey: name + "Bin")
        }
        func reply(_ chain: [ModelFallback]) -> String? {
            var result: String?
            app.desktopAnswer("Write a status", chain: chain) { result = $0 }
            return spin(until: { result != nil }) ? statusReply(result ?? "") : nil
        }
        func codexSays(_ text: String) -> String {  // codex exec --json's stdout for one reply
            let message = #"{"type":"item.completed","item":{"type":"agent_message","text":"# + text + "}}"
            return "echo " + shellQuote(message) + "; echo " + shellQuote(#"{"type":"turn.completed"}"#)
        }
        try install("codex", codexSays(#""{\"line\":\"Codex\"}""#))
        try install("agy", #"echo '{"event":"result","result":{"status":"SUCCESS","response":"{\"line\":\"Antigravity\"}"}}'"#)
        check("desktop helpers read each CLI alone", reply([codex]) == "Codex" && reply([agy]) == "Antigravity")
        try install("codex", "echo 'HTTP 429' >&2; exit 1")
        check("desktop helpers retry after a quota error", reply([codex, agy]) == "Antigravity" && app.greenlight.isLocallyCapped("codex"))
        app.greenlight.localLimitUntil = [:]
        // a plain quota or sign-in line at exit 0 is codex's own, never a tool step: it holds codex or moves on
        try install("codex", "echo 'HTTP 429 Too Many Requests'")
        check("desktop helpers retry after a plain quota line at exit 0", reply([codex, agy]) == "Antigravity" && app.greenlight.isLocallyCapped("codex"))
        app.greenlight.localLimitUntil = [:]
        try install("codex", "echo 'warning: config file ignored'; echo 'Not logged in \u{00B7} Please run /login' >&2")
        check("desktop helpers move on from a plain sign-in line at exit 0", reply([codex, agy]) == "Antigravity" && !app.greenlight.isLocallyCapped("codex"))
        // a dev copy's run on the host's CLI, through the real shell template (under errexit + noclobber, as a login profile may set):
        // its stderr comes back apart from the reply
        let fakeShell = dir.appendingPathComponent("loginsh")
        try "#!/bin/sh\nset -eC\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: fakeShell.path)
        let hostTmp = dir.appendingPathComponent("host-tmp")
        try FileManager.default.createDirectory(at: hostTmp, withIntermediateDirectories: false)
        // macOS /usr/bin/mktemp ignores TMPDIR without a template, so route the test's mktemp calls into hostTmp
        let fakeMktemp = dir.appendingPathComponent("mktemp")
        try "#!/bin/sh\nexec /usr/bin/mktemp \"$@\" \"$TMPDIR/gl.XXXXXX\"\n".write(to: fakeMktemp, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: fakeMktemp.path)
        let savedSsh = sshOverride
        defer { sshOverride = savedSsh }
        sshOverride = { remote, _, stdin, onLine, onExit in
            let p = Process(), inPipe = Pipe(), outPipe = Pipe()
            p.executableURL = URL(fileURLWithPath: "/bin/sh"); p.arguments = ["-c", remote]
            p.environment = ["SHELL": fakeShell.path, "PATH": dir.path + ":/usr/bin:/bin", "HOME": NSHomeDirectory(), "TMPDIR": hostTmp.path]
            p.standardInput = inPipe; p.standardOutput = outPipe; p.standardError = FileHandle.nullDevice
            guard (try? p.run()) != nil else { onExit(-1); return p }
            inPipe.fileHandleForWriting.write(Data(stdin.utf8)); try? inPipe.fileHandleForWriting.close()
            let text = String(decoding: outPipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            p.waitUntilExit()
            var lines = text.components(separatedBy: "\n")
            if lines.last == "" { lines.removeLast() }
            lines.forEach(onLine); onExit(p.terminationStatus)
            return p
        }
        func hostRun(_ body: String) throws -> (code: Int32, out: String, err: String) {
            try install("codex", body)
            let inv = llmInvocation("Write a status", model: "codex")
            var got: (Int32, String, String)?
            askHostCLI(inv.shell, stdin: inv.stdin, on: "devbox") { got = ($0, $1, $2) }
            return got ?? (-1, "", "")
        }
        let ok = try hostRun("echo 'Reading prompt from stdin...' >&2; " + codexSays(#""{\"line\":\"Codex\"}""#))
        let hostSignedOut = try hostRun("echo 'Error: Not logged in. Run `codex login`' >&2; exit 1")
        check("a dev copy's host CLI run keeps stderr out of the reply and hands it to the sign-in check",
              ok.code == 0 && statusReply(toollessReply("codex", ok.out)) == "Codex" && ok.err.contains("Reading prompt")
              && hostSignedOut.code == 1 && hostSignedOut.out.isEmpty && isAuthErrorText(toollessFailureText("codex", out: hostSignedOut.out, err: hostSignedOut.err)))
        let hostQuotaFail = try hostRun("echo 'HTTP 429 Too Many Requests' >&2; exit 1")
        check("a dev copy's host CLI run surfaces a failed quota line even under errexit",
              hostQuotaFail.code == 1 && hostQuotaFail.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: hostQuotaFail.out, err: hostQuotaFail.err)))
        let hostQuotaErr0 = try hostRun("echo 'HTTP 429 Too Many Requests' >&2")
        check("a dev copy's host CLI run surfaces an exit-0 quota line on stderr",
              hostQuotaErr0.code == 0 && hostQuotaErr0.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: hostQuotaErr0.out, err: hostQuotaErr0.err)))
        let hostQuotaOut0 = try hostRun("echo 'Reading prompt from stdin...' >&2; echo 'HTTP 429 Too Many Requests'")
        check("a dev copy's host CLI run surfaces an exit-0 quota line on stdout",
              hostQuotaOut0.code == 0 && toollessReply("codex", hostQuotaOut0.out).isEmpty && !toollessExitTookTool("codex", hostQuotaOut0.out)
              && isLimitErrorText(toollessFailureText("codex", out: hostQuotaOut0.out, err: hostQuotaOut0.err)))
        let sawTmp = try hostRun(#"test -n "$(ls -A "$TMPDIR")" && "# + codexSays(#""{\"line\":\"Tmp\"}""#))
        var abortCode: Int32 = -1
        askHostCLI("kill -TERM $$", stdin: "", on: "devbox") { code, _, _ in abortCode = code }
        let hostTmpClean = (try? FileManager.default.contentsOfDirectory(atPath: hostTmp.path))?.isEmpty == true
        check("a dev copy's host CLI run cleans its temp files on normal exit and on a SIGTERM to its shell",
              sawTmp.code == 0 && statusReply(toollessReply("codex", sawTmp.out)) == "Tmp" && abortCode == 143 && hostTmpClean)
        // a mark line that never got written (printf failed on a still-open stdout): its stderr stays out of the reply
        try "#!/bin/sh\nset -eC\nprintf() { return 1; }\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        let noMark = try hostRun("echo 'Reading prompt from stdin...' >&2; " + codexSays(#""{\"line\":\"NoMark\"}""#))
        check("a dev copy's host CLI run drops stderr when its mark line fails",
              noMark.code == 0 && statusReply(toollessReply("codex", noMark.out)) == "NoMark" && !noMark.out.contains("Reading prompt") && noMark.err.isEmpty)
        // also exercise zsh -f (macOS default login shell) under errexit + noclobber and SIGTERM cleanup
        try "#!/bin/zsh -f\nset -eC\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        let zshQuota = try hostRun("echo 'HTTP 429 Too Many Requests' >&2; exit 1")
        var zshAbort: Int32 = -1
        askHostCLI("kill -TERM $$", stdin: "", on: "devbox") { code, _, _ in zshAbort = code }
        let zshTmpClean = (try? FileManager.default.contentsOfDirectory(atPath: hostTmp.path))?.isEmpty == true
        check("a dev copy's host CLI run works under zsh errexit + noclobber and cleans temp files on SIGTERM",
              zshQuota.code == 1 && zshQuota.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: zshQuota.out, err: zshQuota.err))
              && zshAbort == 143 && zshTmpClean)
        try install("codex", codexSays(#""{\"line\":\"Codex\"}""#))
        try install("codex", codexSays(#""palette""#))
        try install("agy", #"echo '{"event":"result","result":{"status":"ERROR","error":"Individual quota reached"}}'"#)
        var look: String?
        app.desktopAnswer("Restyle", chain: [agy, codex]) { look = $0 }
        check("desktop helpers retry after a stream quota error", spin(until: { look != nil })
              && look?.trimmingCharacters(in: .whitespacesAndNewlines) == "palette" && app.greenlight.isLocallyCapped("agy"))
        app.greenlight.localLimitUntil = [:]
        // Antigravity's real signed-out failure: its stderr lines and result envelope, exit 1
        try install("agy", #"echo "Error: authentication required. Run 'agy' to log in, then retry." >&2; echo 'error: authentication failed or timed out' >&2; "#
                    + #"echo '{"event":"result","result":{"conversation_id":"","status":"ERROR","response":"","error":"authentication failed or timed out"}}'; exit 1"#)
        var signedOut: String?
        app.desktopAnswer("Restyle", chain: [agy, codex]) { signedOut = $0 }
        check("desktop helpers move on from a signed-out Antigravity", spin(until: { signedOut != nil })
              && signedOut?.trimmingCharacters(in: .whitespacesAndNewlines) == "palette" && !app.greenlight.isLocallyCapped("agy"))
        try install("agy", "exit 127")
        var noNode: String?
        app.desktopAnswer("Restyle", chain: [agy, codex]) { noNode = $0 }
        check("desktop helpers move on from a CLI whose interpreter is missing", spin(until: { noNode != nil })
              && noNode?.trimmingCharacters(in: .whitespacesAndNewlines) == "palette")
        let claude = ModelFallback(harness: "claude", model: "claude-haiku-5-5", effort: "low")
        // an npm CLI under nvm: the interpreter its first line names is in its own folder, and must beat any earlier one on PATH
        let node = "gl-node-\(UUID().uuidString)"
        try install(node, "echo beside")
        ud.removeObject(forKey: node + "Bin")
        let script = dir.appendingPathComponent("claude")
        try Data("#!/usr/bin/env \(node)\n".utf8).write(to: script)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        ud.set(script.path, forKey: "claudeBin")
        var beside: String?
        app.desktopAnswer("Restyle", chain: [claude]) { beside = $0 }
        check("desktop helpers find the interpreter beside the CLI", spin(until: { beside != nil })
              && beside?.trimmingCharacters(in: .whitespacesAndNewlines) == "beside")
        let shadowDir = dir.appendingPathComponent("shadow")
        try FileManager.default.createDirectory(at: shadowDir, withIntermediateDirectories: false)
        let shadowNode = shadowDir.appendingPathComponent(node)
        try "#!/bin/bash\necho wrong >&2; exit 1\n".write(to: shadowNode, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: shadowNode.path)
        let shadowed: String? = {
            let oldPath = ProcessInfo.processInfo.environment["PATH"]
            defer { if let oldPath { setenv("PATH", oldPath, 1) } else { unsetenv("PATH") } }
            setenv("PATH", shadowDir.path + ":" + (oldPath ?? "/usr/bin:/bin"), 1)
            var out: String?
            app.desktopAnswer("Restyle", chain: [claude]) { out = $0 }
            return spin(until: { out != nil }) ? out?.trimmingCharacters(in: .whitespacesAndNewlines) : nil
        }()
        check("desktop helpers prefer the interpreter beside the CLI over an earlier one on PATH", shadowed == "beside")
        let nvmPath = helperCallPath(bin: "/h/.nvm/versions/node/v22.4.0/bin/claude", home: "/h", inherited: "/usr/bin:/bin")
        let barePath = helperCallPath(bin: "claude", home: "/h", inherited: "/usr/bin:/bin")
        let relPath = helperCallPath(bin: "./claude", home: "/h", inherited: "")
        let colonPath = helperCallPath(bin: "/h/tools:/tmp/claude", home: "/h", inherited: "/usr/bin:/bin")
        check("helperCallPath puts a clean absolute CLI folder before Homebrew/local and omits empty, relative, or colon folders",
              nvmPath == "/h/.nvm/versions/node/v22.4.0/bin:/h/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
              && barePath == "/h/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
              && relPath == "/h/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
              && colonPath == "/h/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        // Claude Code 1.0.100, still in ~/.claude/local: it refuses --safe-mode, and on a newer Node it dies with a stack trace
        func restyle(_ body: String) throws -> String? {
            try install("claude", body)
            var got: String?
            app.desktopAnswer("Restyle", chain: [claude, codex]) { got = $0 }
            return spin(until: { got != nil }) ? got?.trimmingCharacters(in: .whitespacesAndNewlines) : nil
        }
        let refused = try restyle("echo \"error: unknown option '--safe-mode'\" >&2; exit 1")
        let crashed = try restyle("echo 'TypeError: undefined is not a function' >&2; exit 1")
        check("desktop helpers move on from a Claude too old for their flags or its Node", refused == "palette" && crashed == "palette")
        let failed = try restyle("echo 'API Error: 500'; exit 1")
        let killed = try restyle("kill -TERM $$")
        check("desktop helpers stop at a run that started and failed, or was killed", failed == "" && killed == "")
    } catch { check("desktop helper CLI setup", false) }
}

func runSelfClearingNotificationUnitTests(check: (String, Bool) -> Void) {
    let c = Core(session: -9041)
    defer {
        try? FileManager.default.removeItem(at: c.transcriptFile)
        try? FileManager.default.removeItem(at: c.questionsURL)
    }
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(secondsFromGMT: 0)!
    func at(_ hour: Int, _ minute: Int = 0) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: 18, hour: hour, minute: minute))!
    }
    var clock = at(14, 0)
    c.awayCalendar = cal
    c.awayClock = { clock }
    c.awayHoursEnabled = true
    c.bannerBudget = 10
    c.resetBannerBudget()
    let prevQuiet = ud.bool(forKey: "quiet")
    let prevGrace = Core.outboxGrace
    Core.outboxGrace = 0
    defer {
        ud.set(prevQuiet, forKey: "quiet")
        Core.outboxGrace = prevGrace
    }
    ud.set(false, forKey: "quiet")
    c.ping("#start 0")

    // 1. Keyed resolve & keyless resolve_record retract their banners
    c.retractedBannerIDs = []
    c.ping(#"{"ts": 1797600000, "text": "ws-ret: ship it?\nOptions: ship | hold", "key": "ws-ret", "ping_kind": "goal"}"#)
    c.ping(#"{"resolve": "ws-ret", "why": "merged"}"#)
    let keyedRetracted = c.retractedBannerIDs.contains("ws-ret")
        && c.questions.first(where: { $0.key == "ws-ret" })?.answer == "(resolved: merged)"
    c.retractedBannerIDs = []
    c.ping(#"{"ts": 1797600010, "record": "rec-k1", "text": "freeform alert?\nOptions: ok | no", "ping_kind": "other"}"#)
    c.ping(#"{"resolve_record": "rec-k1", "reason": "head moved"}"#)
    let keylessRetracted = c.retractedBannerIDs.contains("question:freeform alert?")
        && c.questions.first(where: { $0.record == "rec-k1" })?.answer == "(resolved: head moved)"
    check("self-clear: resolve and resolve_record retract delivered banners and mark questions resolved",
          keyedRetracted && keylessRetracted)

    // 2. Superseded ping (delivered or away-held alert) under suppressed delivery (quiet) still retracts prior banner
    c.retractedBannerIDs = []
    c.ping(#"{"ts": 1797600020, "text": "ws-sup: v1?\nOptions: a | b", "key": "ws-sup", "ping_kind": "goal"}"#)
    ud.set(true, forKey: "quiet")
    c.ping(#"{"ts": 1797600025, "text": "ws-sup: v2?\nOptions: a | b", "key": "ws-sup", "ping_kind": "goal"}"#)
    let suppressedSupersededRetracted = c.retractedBannerIDs.contains("ws-sup")
    ud.set(false, forKey: "quiet")
    clock = at(4, 0); c.retractedBannerIDs = []; c.lastBanner = nil
    c.notify(title: "Alert", body: "old alert", subtitle: nil, reply: false, id: "alert-sup", delivery: "banner", pingKind: "goal")
    ud.set(true, forKey: "quiet")
    c.notify(title: "Alert", body: "new alert", subtitle: nil, reply: false, id: "alert-sup", delivery: "banner", pingKind: "goal")
    ud.set(false, forKey: "quiet")
    clock = at(8, 30)
    let heldAlertEvicted = c.retractedBannerIDs.contains("alert-sup") && c.flushAwayHeld() == 0
    clock = at(14, 0)
    check("self-clear: suppressed superseding notification retracts prior delivered banner and away-held alert",
          suppressedSupersededRetracted && heldAlertEvicted)

    // 3. Chat-question UUID banners retract on Inbox dismiss, Clear all, and Clear chat
    c.questions = []; c.retractedBannerIDs = []
    var chatQ1 = Question(text: "Pick one?", options: ["x", "y"], ping: false, kind: "chat"); chatQ1.host = host
    c.questions.append(chatQ1)
    c.notify(title: "Done: q1", body: "Pick one?", subtitle: nil, questionID: chatQ1.id, freeform: true, pingKind: "chat")
    let bid1 = c.lastBanner?["bannerID"] as? String ?? ""
    c.answer(chatQ1, "(dismissed)", send: false)
    let chatDismissRetracted = !bid1.isEmpty && c.retractedBannerIDs.contains(bid1)

    c.retractedBannerIDs = []
    var chatQ2 = Question(text: "Pick two?", options: ["x", "y"], ping: false, kind: "chat"); chatQ2.host = host
    c.questions.append(chatQ2)
    c.notify(title: "Done: q2", body: "Pick two?", subtitle: nil, questionID: chatQ2.id, freeform: true, pingKind: "chat")
    let bid2 = c.lastBanner?["bannerID"] as? String ?? ""
    c.clearInbox()
    let clearInboxRetracted = !bid2.isEmpty && c.retractedBannerIDs.contains(bid2)

    c.retractedBannerIDs = []
    c.notify(title: "Morning brief", body: "Summary", subtitle: nil, reply: false, id: "brief:morning",
             delivery: "banner", pingKind: "morning-brief", openChat: true)
    let priorSSHClear = sshOverride
    sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
    c.clear(keepQueue: true)
    sshOverride = priorSSHClear
    let clearChatRetracted = c.retractedBannerIDs.contains("brief:morning")
    check("self-clear: chat UUID banners retract on Inbox dismiss, Clear all, and Clear chat",
          chatDismissRetracted && clearInboxRetracted && clearChatRetracted)

    // 4. Away-held answer -> answerBack preserves original HeldBanner metadata and re-tracks banner IDs
    c.questions = []; c.retractedBannerIDs = []; c.lastBanner = nil
    clock = at(4, 0)
    var heldQ = Question(text: "ws-held: keep?", options: ["yes", "no"], ping: true, ts: clock, key: "ws-held", kind: "agent-stuck")
    heldQ.host = host
    c.questions.append(heldQ)
    c.notify(title: "Greenlight", body: "ws-held: keep?", subtitle: "CustomSub", reply: true, id: "ws-held",
             questionID: heldQ.id, delivery: "banner", pingKind: "agent-stuck", ts: clock)
    var heldMetaOK = false
    if let liveHeld = c.questions.first(where: { $0.id == heldQ.id }) {
        c.answer(liveHeld, "yes", send: false)
        let retractedOnAnswer = c.retractedBannerIDs.contains("ws-held")
        c.answerBack(liveHeld, "yes", "failed", "exit 255")
        clock = at(8, 30)
        let flushed = c.flushAwayHeld()
        heldMetaOK = retractedOnAnswer && flushed == 1 && c.lastBanner?["subtitle"] as? String == "CustomSub"
    }
    // Also verify freeform chat banner re-tracking on answerBack -> retractChatBanners()
    c.questions = []; c.retractedBannerIDs = []; clock = at(4, 0)
    var heldChatQ = Question(text: "Chat held?", options: ["ok"], ping: false, ts: clock, kind: "chat")
    heldChatQ.host = host
    c.questions.append(heldChatQ)
    c.notify(title: "Chat", body: "Chat held?", subtitle: nil, questionID: heldChatQ.id, freeform: true, delivery: "banner", pingKind: "chat", ts: clock)
    var chatRetracked = false
    if let liveChat = c.questions.first(where: { $0.id == heldChatQ.id }) {
        c.answer(liveChat, "ok", send: false)
        c.retractedBannerIDs = []
        c.answerBack(liveChat, "ok", "failed", "exit 255")
        c.retractChatBanners()
        chatRetracked = !c.retractedBannerIDs.isEmpty
    }
    c.questions = []
    check("self-clear: answer->answerBack preserves original away HeldBanner subtitle and re-tracks chat banners",
          heldMetaOK && chatRetracked)

    // 5. Away-held pane banners track cleanly, isolate sibling panes, and round banners retract on recordRound
    c.retractedBannerIDs = []; c.lastBanner = nil
    clock = at(4, 0)
    c.notify(title: "Pane 1", body: "waiting 1", subtitle: nil, reply: false, id: "pane-b1",
             pane: ["wid": 1, "pane": 1, "ws": "ws-shared"], delivery: "banner", pingKind: "agent-waiting")
    c.notify(title: "Pane 2", body: "waiting 2", subtitle: nil, reply: false, id: "pane-b2",
             pane: ["wid": 1, "pane": 2, "ws": "ws-shared"], delivery: "banner", pingKind: "agent-waiting")
    c.retractPaneBanners(wid: 1, pane: 1)
    let pane1Only = c.retractedBannerIDs.contains("pane-b1") && !c.retractedBannerIDs.contains("pane-b2")
    clock = at(8, 30)
    let pane2Flushed = c.flushAwayHeld() == 1 && c.lastBanner?["bannerID"] as? String == "pane-b2"
    c.retractPaneBanners(ws: "ws-shared")
    let wsRetracted = c.retractedBannerIDs.contains("pane-b2")
    c.notify(title: "Round", body: "2 waiting", subtitle: nil, reply: false, id: "round:09:00",
             delivery: "banner", pingKind: "round")
    c.recordRound(slot: "09:00", n: 2, settled: 2, answered: 2, secs: 5)
    let roundRetracted = c.retractedBannerIDs.contains("round:09:00")
    // Re-holding an away-held banner with the same id clears old pane tracking without spurious NC retraction
    c.retractedBannerIDs = []; c.lastBanner = nil; clock = at(4, 0)
    c.notify(title: "Pane rehold", body: "v1", subtitle: nil, reply: false, id: "pane-rehold",
             pane: ["wid": 1, "pane": 1, "ws": "ws-a"], delivery: "banner", pingKind: "agent-waiting")
    c.notify(title: "Pane rehold", body: "v2", subtitle: nil, reply: false, id: "pane-rehold",
             pane: ["wid": 1, "pane": 2, "ws": "ws-b"], delivery: "banner", pingKind: "agent-waiting")
    let noSpuriousRetract = c.retractedBannerIDs.isEmpty
    c.retractPaneBanners(wid: 1, pane: 1)
    let oldPaneUntracked = c.retractedBannerIDs.isEmpty
    c.retractPaneBanners(wid: 1, pane: 2)
    let newPaneRetracted = c.retractedBannerIDs.contains("pane-rehold")
    clock = at(8, 30)
    let reholdFlushedZero = c.flushAwayHeld() == 0
    check("self-clear: pane retraction isolates sibling panes, tracks away-held banners, re-holds cleanly, and clears round banners",
          pane1Only && pane2Flushed && wsRetracted && roundRetracted && noSpuriousRetract && oldPaneUntracked && newPaneRetracted && reholdFlushedZero)

    // 6. reopenResolved waits for decisions.py reopen SSH confirmation (no premature race) and deduplicates in-flight clicks
    c.questions = []
    var rq1 = Question(text: "ws-reopen: still needed?", options: ["yes", "no"], ping: true, ts: Date(), key: "ws-reopen", kind: "goal")
    rq1.record = "rec-r1"; rq1.answer = "(resolved: merged)"; rq1.bannerReason = "old"; rq1.host = host
    var rq2 = Question(text: "ws-fail-reopen: gone?", options: ["yes", "no"], ping: true, ts: Date(), key: "ws-fail-reopen", kind: "goal")
    rq2.record = "rec-r2"; rq2.answer = "(resolved: merged)"; rq2.host = host
    c.questions = [rq1, rq2]
    var seenCmds = [(String, String)]()
    var pendingComplete: (() -> Void)?
    let priorSSHReopen = sshOverride
    sshOverride = { remote, _, stdin, onLine, onExit in
        seenCmds.append((remote, stdin))
        if stdin.contains("rec-r1") {
            pendingComplete = {
                onLine(#"{"ok":true,"id":"rec-r1","key":"ws-reopen"}"#)
                onExit(0)
            }
        } else {
            onLine(#"{"ok":false,"why":"already answered"}"#)
            onExit(0)
        }
        return Process()
    }
    c.reopenResolved(rq1)
    c.reopenResolved(rq1)  // second click while in-flight is ignored
    let heldUntilConfirmed = c.questions.first { $0.id == rq1.id }?.answer == "(resolved: merged)" && seenCmds.count == 1
    pendingComplete?()
    c.reopenResolved(rq2)
    sshOverride = priorSSHReopen
    let reopened1 = c.questions.first { $0.id == rq1.id }
    let reverted2 = c.questions.first { $0.id == rq2.id }
    check("self-clear: reopenResolved waits for host confirmation, dedupes in-flight clicks, and keeps resolved on rejection",
          heldUntilConfirmed && seenCmds.count == 2
          && seenCmds[0].0.contains("decisions.py reopen")
          && seenCmds[0].1.contains("rec-r1")
          && reopened1?.answer == nil && reopened1?.deferredToRound == true && reopened1?.bannerReason == nil
          && reverted2?.answer == "(resolved: merged)")

    // 7. Real SwiftUI Inbox view: AUTO-CLEARED header is a real AX Button, expands and clicks Reopen
    NSApp.finishLaunching()
    let axApp = AXUIElementCreateApplication(getpid())
    let enhanced = "AXEnhancedUserInterface" as CFString
    AXUIElementSetAttributeValue(axApp, enhanced, kCFBooleanTrue)
    defer { AXUIElementSetAttributeValue(axApp, enhanced, kCFBooleanFalse) }
    c.inboxShowAutoCleared = false
    var uiQ = Question(text: "ws-ui-auto: review?", options: ["ok", "no"], ping: true, ts: Date(), key: "ws-ui-auto", kind: "goal")
    uiQ.record = "rec-ui1"; uiQ.answer = "(resolved: head moved)"; uiQ.host = host
    c.questions = [uiQ]
    let priorSSHUI = sshOverride
    sshOverride = { _, _, _, onLine, onExit in onLine(#"{"ok":true}"#); onExit(0); return Process() }
    defer { sshOverride = priorSSHUI }
    let hostView = NSHostingView(rootView: Inbox(c: c).frame(width: 420, height: 340))
    let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 340), styleMask: [.titled], backing: .buffered, defer: false)
    win.contentView = hostView
    win.orderBack(nil)
    defer { win.orderOut(nil) }
    hostView.layoutSubtreeIfNeeded()
    let valueSel = NSSelectorFromString("accessibilityValue")
    func textIn(_ node: AnyObject) -> String {
        var parts = [String]()
        if let l = node.accessibilityLabel?(), !l.isEmpty { parts.append(l) }
        if let t = node.accessibilityTitle?(), !t.isEmpty { parts.append(t) }
        if let st = node as? NSAccessibilityStaticText, let v = st.accessibilityValue(), !v.isEmpty {
            parts.append(v)
        } else if let obj = node as? NSObject, obj.responds(to: valueSel),  // SwiftUI's text nodes don't all cast
                  let v = obj.perform(valueSel)?.takeUnretainedValue() as? String, !v.isEmpty {
            parts.append(v)
        }
        for child in (node.accessibilityChildren?() as? [AnyObject]) ?? [] { parts.append(textIn(child)) }
        return parts.joined(separator: " ")
    }
    func findButton(_ root: AnyObject, containing needle: String) -> AnyObject? {
        if root.accessibilityRole?() == .button && textIn(root).contains(needle) { return root }
        for child in (root.accessibilityChildren?() as? [AnyObject]) ?? [] {
            if let hit = findButton(child, containing: needle) { return hit }
        }
        return nil
    }
    spin(until: { findButton(hostView, containing: "AUTO-CLEARED") != nil })
    let toggleBtn = findButton(hostView, containing: "AUTO-CLEARED")
    let pressedToggle = toggleBtn?.accessibilityPerformPress?() == true
    spin(until: { c.inboxShowAutoCleared && findButton(hostView, containing: "Reopen") != nil })
    let reopenBtn = findButton(hostView, containing: "Reopen")
    let pressedReopen = reopenBtn?.accessibilityPerformPress?() == true
    spin(until: { c.questions.first(where: { $0.id == uiQ.id })?.answer == nil })
    check("self-clear: Inbox AUTO-CLEARED button expands and real Reopen button press restores question",
          pressedToggle && pressedReopen && c.questions.first(where: { $0.id == uiQ.id })?.answer == nil)

    // 8. With Verbose off, a failed Reopen says why in its row: offline host (retry offered), a refusal (no button), a stuck host (deadline)
    let priorVerbose = c.verbose
    c.verbose = false
    defer { c.verbose = priorVerbose }
    var offQ = Question(text: "ws-off: review?", options: ["ok", "no"], ping: true, ts: Date(), key: "ws-off", kind: "goal")
    offQ.record = "rec-off"; offQ.answer = "(resolved: head moved)"; offQ.host = "mini"
    c.questions = [offQ]
    c.inboxShowAutoCleared = true
    var finish: ((Int32) -> Void)?
    var reply: ((String) -> Void)?
    sshOverride = { _, _, _, onLine, onExit in reply = onLine; finish = onExit; return Process() }
    func press(_ label: String) -> Bool {
        spin(until: { findButton(hostView, containing: label) != nil })
        return findButton(hostView, containing: label)?.accessibilityPerformPress?() == true
    }
    func shows(_ s: String) -> Bool {
        spin(until: { textIn(hostView).contains(s) })
        return textIn(hostView).contains(s)
    }
    func cleared() -> Bool { c.questions.first(where: { $0.id == offQ.id })?.answer == "(resolved: head moved)" }
    let feedBefore = c.feed.lines.count
    let pressedOffline = shows("ws-off") && press("Reopen")  // wait for this row: the last test's Reopen is drawn until SwiftUI updates
    let showsBusy = shows("Reopening…")
    finish?(255)
    let offlineShown = shows("Couldn’t reach mini. Check that it’s online, then try again.") && cleared()
    check("self-clear: an offline host's failed Reopen shows its reason in the row with Verbose off",
          pressedOffline && showsBusy && offlineShown && c.feed.lines.count == feedBefore)
    let pressedRetry = press("Try again")
    let clearedOnRetry = c.reopenFailures.isEmpty
    reply?(#"{"ok":false,"why":"not found or already answered"}"#); finish?(0)
    let refusalShown = shows("already answered or removed") && cleared()
    // the accessibility tree can drop the button a moment after the text appears
    let noButton = spin(until: { findButton(hostView, containing: "Try again") == nil && findButton(hostView, containing: "Reopen") == nil })
    let refusedOK = pressedRetry && clearedOnRetry && refusalShown && noButton
    if !refusedOK { print("refused: pressed \(pressedRetry), cleared \(clearedOnRetry), shown \(refusalShown), no button \(noButton); \(textIn(hostView))") }
    check("self-clear: a refused Reopen shows its reason in the row and offers no retry", refusedOK)
    // Opened again by its host and auto-cleared once more: the old refusal must not hide the new row's Reopen
    c.questions[0].answer = nil
    c.questions[0].answer = "(resolved: head moved)"
    check("self-clear: a question auto-cleared again doesn't keep its old Reopen error",
          c.reopenFailures.isEmpty && press("Reopen"))
    c.questions[0].answer = nil  // its host opened it while that request was still out
    finish?(255)
    let droppedLate = c.reopenFailures.isEmpty && c.reopeningIDs.isEmpty
    c.questions[0].answer = "(resolved: head moved)"
    check("self-clear: a Reopen that fails after its question opened again leaves no error behind",
          droppedLate && press("Reopen") && c.reopeningIDs.contains(offQ.id))
    c.inboxOpen = true
    c.inboxOpen = false  // closed while the host is still asked
    finish?(255)
    c.inboxOpen = false  // as opening Chat or Settings does
    let lateKept = c.reopenFailures[offQ.id]?.canRetry == true
    c.inboxOpen = true
    c.inboxOpen = false  // closing the inbox forgets the error, so Reopen is offered again
    let forgotten = c.reopenFailures.isEmpty
    check("self-clear: a Reopen that fails after the inbox closed keeps its reason until the inbox is opened and closed",
          lateKept && forgotten)
    c.inboxShowAutoCleared = true
    let priorDeadline = Core.reopenDeadline
    Core.reopenDeadline = 0.2
    defer { Core.reopenDeadline = priorDeadline }
    let pressedStuck = press("Reopen")  // the host never answers
    let stuckShown = shows("mini took too long to answer. Try again.") && cleared() && c.reopeningIDs.isEmpty
    Core.reopenDeadline = 60
    reply?(#"{"ok":true}"#); finish?(0)  // its late answer is ignored
    check("self-clear: a Reopen the host never answers times out with a reason and a retry",
          forgotten && pressedStuck && stuckShown && cleared())
    let pressedAgain = press("Try again")
    reply?(#"{"ok":true}"#); finish?(0)
    check("self-clear: a successful Reopen clears the row's error",
          pressedAgain && c.reopenFailures.isEmpty && c.questions.first(where: { $0.id == offQ.id })?.answer == nil)
    let newer = ReopenFailure(why: "a newer question for this key is already open", exit: 0, host: "mini")
    let crash = ReopenFailure(why: "OSError: disk full", exit: 0, host: "mini"), local = ReopenFailure(why: nil, exit: 255, host: "local")
    check("self-clear: Reopen failures read as plain words, with the raw reason kept as detail",
          !newer.canRetry && newer.text.contains("Answer that one") && crash.canRetry && !crash.text.contains("OSError")
          && crash.detail == "OSError: disk full" && local.canRetry && !local.text.contains("reach") && local.detail == "exit 255")
}
