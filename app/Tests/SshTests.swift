import AppKit
import Foundation

/// `python3 tests/ssh_loopback.py exec Greenlight --sshtest`: the app's own ssh against a real sshd on 127.0.0.1 (#780). Its
/// SSHExecutor and SshMux through drops, a wedged connection, an offline host and a refused key; a pane's ssh; and Core's answers,
/// reopens and chat turns, checked in that machine's decisions.jsonl. GREENLIGHT_SSHTEST_CTL takes the machine down and up.
func sshTest() -> Never {
    app.setActivationPolicy(.accessory)
    let env = ProcessInfo.processInfo.environment
    guard let ctl = env["GREENLIGHT_SSHTEST_CTL"], let log = env["GREENLIGHT_SSHTEST_LOG"], !isLocalHost(host), sshBin != "/usr/bin/ssh" else {
        print("FAIL --sshtest needs its loopback machine: python3 tests/ssh_loopback.py exec <binary> --sshtest"); exit(2)
    }
    // Never this Mac's login Keychain (its prompt would hang a headless run): it holds nothing, and keeps nothing
    keychainOps = KeychainOps(copy: { _, _ in errSecItemNotFound }, update: { _, _ in errSecItemNotFound },
                              add: { _, _ in errSecSuccess }, delete: { _ in errSecItemNotFound })
    signal(SIGPIPE, SIG_IGN)  // as App does: an ssh can die between our write and its read
    var total = 0, failed = 0
    func check(_ what: String, _ ok: Bool, _ saw: @autoclosure () -> Any = "") {
        total += 1; if !ok { failed += 1 }
        print(ok ? "ok  " : "FAIL", what, ok ? "" : "— saw: \(saw())"); fflush(stdout)
    }
    @discardableResult func spin(_ secs: Double = 20, until ok: () -> Bool) -> Bool {
        let end = Date() + secs
        while !ok() { if Date() > end { return false }; RunLoop.main.run(until: Date() + 0.01) }
        return true
    }
    func machine(_ action: String) {
        let r = Subprocess.runBounded(exe: ctl, args: [action], timeout: 30)
        if !r.succeeded { check("the loopback machine: \(action)", false, r.stderrTail) }
    }
    /// Connections that signed in so far: commands sharing one count once.
    let there = (log as NSString).deletingLastPathComponent + "/home"  // the machine's home, read here with no ssh in the way
    func onDisk(_ name: String) -> String? { try? String(contentsOfFile: "\(there)/\(name)", encoding: .utf8) }
    func logins() -> Int { ((try? String(contentsOfFile: log, encoding: .utf8)) ?? "").components(separatedBy: "Accepted publickey").count - 1 }

    final class Call { var out = [String](), result: RPCResult?, finishes = 0, replaced = 0 }
    let ex = SSHExecutor()
    func start(_ cmd: String, mux: Bool = true) -> Call {
        let c = Call()
        ex.stream(cmd, on: host, mux: mux, onReplace: { _ in c.replaced += 1 }, onLine: { c.out.append($0) }, onFinish: { c.result = $0; c.finishes += 1 })
        return c
    }
    func rpc(_ cmd: String, mux: Bool = true) -> Call {
        let c = start(cmd, mux: mux)
        spin(until: { c.result != nil })
        return c
    }
    func said(_ c: Call) -> String { "\(c.out) rc \(c.result?.exitCode ?? -99) finishes \(c.finishes) replaced \(c.replaced) \(c.result?.stderrTail ?? "")" }

    // 1. The shared connection (SshMux)
    let pool = SshMux(name: "rpc")
    sshRpcMux = pool
    func warm() -> Bool { guard let s = pool.acquire(host: host) else { return false }; pool.release(s); return true }  // acquire starts one when there's none
    let warmed = spin(until: warm), n0 = logins()
    let one = rpc("echo one"), two = rpc("echo two")
    check("ssh mux: commands run over one shared connection", warmed && one.out == ["one"] && two.out == ["two"] && logins() == n0,
          "warmed \(warmed) \(said(one)) \(said(two)) logins \(n0)→\(logins())")

    // Two pools (term and rpc) for the same host must use distinct socket paths so one never unlinks the other (#986)
    let termPool = SshMux(name: "term")
    let termWarmed = spin(until: { guard let s = termPool.acquire(host: host) else { return false }; termPool.release(s); return true })
    let rpcSlotCheck = pool.acquire(host: host), termSlotCheck = termPool.acquire(host: host)
    let distinctSockets = rpcSlotCheck != nil && termSlotCheck != nil && rpcSlotCheck?.sockPath != termSlotCheck?.sockPath
        && SshMux.socketReady(rpcSlotCheck?.sockPath ?? "") && SshMux.socketReady(termSlotCheck?.sockPath ?? "")
    if let s = rpcSlotCheck { pool.release(s) }
    if let s = termSlotCheck { termPool.release(s) }
    let rpcSockPath = rpcSlotCheck?.sockPath ?? ""
    termPool.stopAll()
    let nAfterTermStop = logins(), stillWarm = rpc("echo still-warm")
    check("ssh mux: term and rpc pools keep separate sockets and stopping one leaves the other warm (#986)",
          termWarmed && distinctSockets && SshMux.socketReady(rpcSockPath) && stillWarm.out == ["still-warm"] && logins() == nAfterTermStop,
          "termWarmed \(termWarmed) distinct \(distinctSockets) ready \(SshMux.socketReady(rpcSockPath)) \(said(stillWarm)) logins \(nAfterTermStop)→\(logins())")

    // Direct (mux: false) RPCs must bypass ControlMaster auto in ssh_config and record cmd_bytes on ssh_exit (#986)
    let netRoot = ((log as NSString).deletingLastPathComponent as NSString).deletingLastPathComponent
    let sshCfgPath = "\(netRoot)/ssh_config", userCmSock = "\(netRoot)/user-cm.sock"
    if let origCfg = try? String(contentsOfFile: sshCfgPath, encoding: .utf8) {
        let cmCfg = origCfg.replacingOccurrences(of: "Host \(host)\n",
                                                 with: "Host \(host)\n  ControlMaster auto\n  ControlPath \(userCmSock)\n  ControlPersist 30\n")
        try? cmCfg.write(toFile: sshCfgPath, atomically: true, encoding: .utf8)
        defer {
            try? origCfg.write(toFile: sshCfgPath, atomically: true, encoding: .utf8)
            unlink(userCmSock)
        }
        // The user's own master, already up: ControlMaster=no alone would still go through it
        let userMaster = Subprocess.runBounded(exe: sshBin, args: ["-o", "BatchMode=yes", host, "true"], timeout: 30)
        let userUp = userMaster.succeeded && SshMux.socketReady(userCmSock)
        defer { _ = Subprocess.runBounded(exe: sshBin, args: ["-O", "exit", host], timeout: 10) }
        let nDirect = logins()
        let directCmd = "echo direct-no-cm"
        let directRpc = rpc(directCmd, mux: false)
        Diag.q.sync {}
        let diagLines = (try? String(contentsOf: Diag.url, encoding: .utf8))?.split(separator: "\n") ?? []
        let lastSshExit = diagLines.reversed().compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
            .first { $0["kind"] as? String == "ssh_exit" }
        let expectedBytes = remoteArgv(directCmd, on: host).1.last?.utf8.count
        check("ssh direct: mux:false signs in by itself beside a live ssh_config ControlMaster and logs cmd_bytes on ssh_exit (#986)",
              directRpc.out == ["direct-no-cm"] && directRpc.result?.exitCode == 0 && userUp && logins() == nDirect + 1
              && (lastSshExit?["cmd_bytes"] as? Int) == expectedBytes,
              "\(said(directRpc)) userUp \(userUp) logins \(nDirect)→\(logins()) cmd_bytes \(String(describing: lastSshExit?["cmd_bytes"])) expected \(String(describing: expectedBytes))")
    } else {
        check("ssh direct: readable loopback ssh_config", false, sshCfgPath)
    }

    // A host whose .bashrc prints, its last line left open: none of it reaches the command's reader, streamed or whole
    _ = rpc("printf 'Welcome back\\n{\"motd\":1}\\nAgent pid 7' > ~/.startup-prints")
    let split = rpc("echo one; echo two"), quiet = rpc("true")
    var whole: RPCResult?
    ex.run("echo '{\"ok\":1}'", on: host) { whole = $0 }
    spin(until: { whole != nil })
    _ = rpc("rm ~/.startup-prints")
    check("ssh: what a host's startup files print is no part of an answer",
          split.out == ["one", "two"] && quiet.out.isEmpty && whole?.stdout == "{\"ok\":1}\n", "\(said(split)) | \(said(quiet)) | \(whole?.stdout ?? "none")")

    machine("drop")  // nobody was using it: the next command must not notice
    let after = rpc("echo after")
    check("ssh mux: the first command after a dropped connection still runs, once", after.out == ["after"] && after.finishes == 1, said(after))
    let back = spin(until: warm), n1 = logins(), shared = rpc("echo shared")
    check("ssh mux: a new shared connection replaces the dropped one", back && shared.out == ["shared"] && logins() == n1, "back \(back) \(said(shared)) logins \(n1)→\(logins())")

    machine("freeze")  // a wedged connection: up, never answers
    let wedged = start("echo rescued")
    spin(0.3, until: { wedged.result != nil })
    let silent = wedged.result == nil
    machine("drop")
    spin(until: { wedged.result != nil })
    check("ssh mux: a command waiting on a wedged connection runs once that connection dies, and is answered once",
          silent && wedged.out == ["rescued"] && wedged.finishes == 1, said(wedged))

    // Started there, cut off within 3 s, not a byte back: the app runs it again directly, once, and hands its owner the new process
    // (a loaded machine can take longer than that to cut it: then it isn't the case under test, so try again)
    var cut = Call(), began = false, inTime = false
    for _ in 0..<4 where !inTime {
        try? FileManager.default.removeItem(atPath: "\(there)/cuts")
        began = spin(until: warm)
        let t0 = Date()
        cut = start("echo x >> ~/cuts; if [ $(wc -l < ~/cuts) -gt 1 ]; then echo rerun; else sleep 8; echo late; fi")
        began = spin(until: { onDisk("cuts") == "x\n" }) && began
        machine("drop")
        spin(until: { cut.result != nil })
        inTime = Date().timeIntervalSince(t0) < 2.8 || cut.replaced > 0
    }
    check("ssh mux: a command cut off before any output is run again directly, once, and its owner gets the new process",
          began && inTime && cut.out == ["rerun"] && cut.finishes == 1 && cut.replaced == 1 && onDisk("cuts") == "x\nx\n", "began \(began) in time \(inTime) \(said(cut))")

    spin(until: warm)
    let midway = start("echo x >> ~/runs; echo first; sleep 5; echo last")
    spin(until: { !midway.out.isEmpty })
    machine("drop")
    spin(4, until: { midway.result != nil })
    check("ssh mux: a connection lost after some output fails with 255 and never runs the command twice",
          midway.out == ["first"] && midway.result?.exitCode == 255 && midway.finishes == 1 && midway.replaced == 0
          && onDisk("runs") == "x\n", "\(said(midway)) runs \(onDisk("runs") ?? "nil")")

    // 2. A pane's ssh: the shared connection drops under it, and a direct one opens
    func pane(_ args: [String], drop: Bool) -> (out: String, code: Int32?) {
        let p = Pty(); var out = Data(), code: Int32?
        p.onOutput = { out.append($0) }; p.onExit = { code = $0 }
        p.start(cols: 80, rows: 24, exe: sshBin, args: args)
        spin(until: { String(decoding: out, as: UTF8.self).contains("pane-up") || code != nil })
        if drop { machine("drop") }
        spin(8, until: { code != nil })
        p.stop()
        return (String(decoding: out, as: UTF8.self), code)
    }
    spin(until: warm)
    if let slot = pool.acquire(host: host) {
        let n = logins(), lost = pane(SshMux.slaveArgs(host: host, sockPath: slot.sockPath, remoteCmd: "echo pane-up; sleep 20"), drop: true)
        pool.release(slot)
        check("ssh pane: a dropped shared connection ends the pane with 255, the code terminal.html reconnects on",
              lost.out.contains("pane-up") && lost.code == 255 && logins() == n, "\(lost) logins \(n)→\(logins())")
    } else { check("ssh pane: a shared connection to open it on", false) }
    let direct = pane(SshMux.directArgs(host: host, devArgs: [], remoteCmd: "echo pane-up"), drop: false)
    check("ssh pane: one opened directly works right after, with no shared connection", direct.out.contains("pane-up") && direct.code == 0, direct)

    // 3. An offline host, and one that refuses us
    machine("stop")
    let off = rpc("echo off")
    check("ssh offline: a command fails with 255, once, and says which host didn't answer",
          off.out.isEmpty && off.finishes == 1 && off.result?.exitCode == 255 && off.result.map { noAnswer(host: host, result: $0) } == "\(host) didn't answer (exit 255)"
          && Diag.classify(off.result?.stderrTail ?? "") == "network", said(off))
    machine("start")
    let on = rpc("echo on")
    pool.retireAll()  // the network came back: what wake and roam do, instead of waiting out the failure's cooldown
    let rejoined = spin(4, until: warm), n2 = logins(), again = rpc("echo again")
    check("ssh offline: back online, the next command works and the shared connection returns at once",
          on.out == ["on"] && rejoined && again.out == ["again"] && logins() == n2, "\(said(on)) rejoined \(rejoined) \(said(again)) logins \(n2)→\(logins())")
    machine("refuse")
    let refused = rpc("echo in", mux: false)
    check("ssh refused: a host that won't have our key fails with 255 and never prompts",
          refused.out.isEmpty && refused.result?.exitCode == 255 && Diag.classify(refused.result?.stderrTail ?? "") == "auth", said(refused))
    machine("allow")

    // 4. Core: answers to the host that asked
    let c = Core(session: -9101)
    let keep = c.modelFallbacks
    c.model = "claude-haiku-5-5"; c.modelFallbacks = nil
    var states = [String]()
    c.onAnswer = { _, _, state, _ in states.append(state) }
    func onHost(_ code: String, _ args: String...) -> String {
        rpc("cd \(shellPath(greenlightCode))/scripts && GREENLIGHT_HOME=\(shellPath(greenlightHome)) python3 -c \(([code] + args).map(shellQuote).joined(separator: " "))", mux: false)
            .out.joined(separator: "\n")
    }
    func ask(_ text: String, _ key: String) -> (q: Question, record: String)? {  // on the host, and its outbox line here
        let rid = onHost("import decisions, sys; print(decisions.asked(sys.argv[1], 'ping', sys.argv[2], [sys.argv[2]], 'agent-waiting'))", text, key)
        guard let d = try? JSONSerialization.data(withJSONObject: ["ts": Date().timeIntervalSince1970, "record": rid, "key": key, "ws": [key],
                                                                   "text": "\(text)\nOptions: Keep them | Leave it", "ping_kind": "agent-waiting"] as [String: Any]) else { return nil }
        c.ping(String(decoding: d, as: UTF8.self), from: host)
        return c.questions.last(where: { $0.record == rid }).map { ($0, rid) }
    }
    func record(_ rid: String) -> [String: Any] {
        var r: RPCResult?
        ex.run("\(pyCmd(on: host))/decisions.py list --json", on: host, mux: false) { r = $0 }
        spin(until: { r != nil })
        return r?.jsonArray()?.first { $0["id"] as? String == rid } ?? [:]
    }
    func here(_ q: Question) -> Question? { c.questions.first { $0.id == q.id } }
    func settled() -> Bool { ["sent", "done", "failed", "stale"].contains(states.last ?? "") }
    if let (q, rid) = ask("ws-a: keep the old assertions?", "ws-a") {
        machine("stop")
        c.answer(q, "Keep them")
        spin(until: settled)
        let offline = states, waits = here(q)?.answer == nil
        machine("start")
        check("answer: one that can't reach its host fails, waits again and is recorded nowhere",
              offline == ["sending", "failed"] && waits && record(rid)["answer"] is NSNull, "\(offline) waits \(waits) \(record(rid))")
        sshRpcMux = nil; states = []
        machine("lose-reply")
        c.answer(here(q) ?? q, "Keep them")
        spin(until: settled)
        let lost = states, waitsAgain = here(q)?.answer == nil, kept = record(rid)["answer"] as? String
        check("answer: the host recorded it but its reply was lost, so here it waits again",
              lost == ["sending", "failed"] && waitsAgain && kept == "Keep them", "\(lost) waits \(waitsAgain) host \(kept ?? "nil")")
        states = []
        c.answer(here(q) ?? q, "Keep them")
        spin(until: settled)
        let retried = states
        spin(60, until: { c.run == nil && c.queue.isEmpty })
        check("answer: its Retry lands on that same record, and Chief there takes its turn",
              retried == ["sending", "sent"] && here(q)?.answer == "Keep them" && record(rid)["answer"] as? String == "Keep them"
              && c.msgs.last?.text.contains("Loopback reply.") == true, "\(retried) \(record(rid)) last: \(c.msgs.last?.text ?? "")")
        sshRpcMux = pool
    } else { check("answer: a question from the host", false) }

    // 5. Core: reopening an auto-cleared question
    if let (q, rid) = ask("ws-b: still needed?", "ws-b") {
        func clear() {
            _ = onHost("import decisions, sys; decisions.resolve(sys.argv[1], 'merged')", "ws-b")
            c.ping(#"{"resolve": "ws-b", "why": "merged"}"#, from: host)
        }
        func reopen() -> ReopenFailure? {
            if let now = here(q) { c.reopenResolved(now) }
            spin(until: { c.reopeningIDs.isEmpty })
            return c.reopenFailures[q.id]
        }
        clear()
        machine("stop")
        let off = reopen()
        machine("start")
        check("reopen: an offline host leaves it cleared on both sides, says so and offers a retry",
              off?.canRetry == true && off?.text.contains("Couldn’t reach \(host)") == true && here(q)?.answer == "(resolved: merged)"
              && record(rid)["closed"] as? String == "resolved: merged", "\(String(describing: off)) \(record(rid))")
        let deadline = Core.reopenDeadline
        Core.reopenDeadline = 1
        machine("freeze")
        let stuck = reopen()
        machine("drop")
        Core.reopenDeadline = deadline
        check("reopen: a host that never answers times out with a retry", stuck?.canRetry == true && stuck?.detail == ReopenFailure.timedOut, String(describing: stuck))
        let ok = reopen()
        check("reopen: the retry opens it on the host and here", ok == nil && here(q)?.answer == nil && record(rid)["closed"] is NSNull, "\(String(describing: ok)) \(record(rid))")
        states = []
        c.answer(here(q) ?? q, "Leave it")
        spin(until: settled)
        spin(60, until: { c.run == nil && c.queue.isEmpty })
        check("reopen: the reopened question takes an answer", states.first == "sending" && states.contains("sent") && record(rid)["answer"] as? String == "Leave it", "\(states) \(record(rid))")
    } else { check("reopen: a question from the host", false) }
    if let (q, rid) = ask("ws-c: ship it?", "ws-c") {
        c.ping(#"{"resolve": "ws-c", "why": "merged"}"#, from: host)  // cleared here, answered there
        _ = onHost("import decisions, sys\nwith decisions.book() as recs: decisions.settle(next(r for r in recs if r['id'] == sys.argv[1]), 'Keep them', 'chat')", rid)
        if let now = here(q) { c.reopenResolved(now) }
        spin(until: { c.reopeningIDs.isEmpty })
        check("reopen: the host refuses one it has an answer for, and no retry is offered",
              c.reopenFailures[q.id]?.canRetry == false && here(q)?.answer == "(resolved: merged)", String(describing: c.reopenFailures[q.id]))
    } else { check("reopen: a second question from the host", false) }

    // 6. A relaunch, with two answers the last run left on their way: one reached the host, one never did
    if let (landed, landedID) = ask("ws-d: rebase it?", "ws-d"), let (lost, lostID) = ask("ws-e: skip it?", "ws-e") {
        _ = onHost("import decisions, sys\nwith decisions.book() as recs: decisions.settle(next(r for r in recs if r['id'] == sys.argv[1]), 'Keep them', 'chat')", landedID)
        let saved = [landed, lost].map { (q: Question) -> Question in
            var q = q
            q.answer = "Keep them"; q.sending = PendingAnswer(since: Date() - 60, heldAt: nil)
            return q
        }
        let file = support.appendingPathComponent("questions--9102.json")
        try? JSONEncoder().encode(saved).write(to: file)
        let next = Core(session: -9102)
        var retry: (() -> Void)?
        next.scheduleReconcile = { _, run in retry = run }
        machine("stop")
        next.reconcileSending(on: host)
        spin(until: { retry != nil })
        let offline = retry != nil && next.questions.allSatisfy { $0.answer != nil && $0.sending != nil }
        machine("start")
        retry?()
        spin(until: { next.questions.allSatisfy { $0.sending == nil } })
        let after = [landed, lost].map { q in next.questions.first { $0.id == q.id }?.answer ?? "open" }
        check("relaunch: an answer the last run left sending is asked about once its host is back: kept if it landed, open again if it didn't",
              offline && after == ["Keep them", "open"] && record(landedID)["answer"] as? String == "Keep them" && record(lostID)["answer"] is NSNull,
              "offline \(offline) \(after)")
    } else { check("relaunch: two questions from the host", false) }

    // 7. A chat turn whose connection drops before the reply (the agent there holds it until ~/go)
    let refollow = Core.refollowDelay
    Core.refollowDelay = 0.5
    let before = c.msgs.count
    c.send("wait for ~/go, then reply")
    spin(until: { c.run?.turnId != nil })
    let running = c.run?.turnId != nil
    machine("drop")
    let reconnecting = spin(until: { c.run?.status.hasPrefix("Reconnecting") == true })
    FileManager.default.createFile(atPath: "\(there)/go", contents: nil)
    spin(60, until: { c.run == nil })
    Core.refollowDelay = refollow
    let new = c.msgs.dropFirst(before).map(\.text)
    check("chat: a turn whose connection drops goes on there, and its reply arrives once", running && reconnecting && new.filter { $0.contains("Loopback reply.") }.count == 1
          && !new.contains { $0.contains("Lost the connection") }, "running \(running) reconnecting \(reconnecting) \(new)")

    // 7b. An oversized --done payload (>256 KB) is bounded before hitting ssh mux packet / argv limits (#986)
    let beforeHuge = c.msgs.count
    c.doneSince = ["Denied: " + String(repeating: "x", count: 300_000)]
    c.send("after oversized done")
    spin(60, until: { c.run == nil && c.queue.isEmpty })
    let afterHuge = c.msgs.dropFirst(beforeHuge).map(\.text)
    check("chat: an oversized --done still succeeds over ssh instead of failing with exit 255 (#986)",
          afterHuge.contains { $0.contains("Loopback reply.") } && !afterHuge.contains { $0.contains("Lost the connection") } && c.doneSince.isEmpty,
          "\(afterHuge) doneSince \(c.doneSince.count)")

    // 7c. Real ssh exit 255 distinguishes auth failure from a lost connection (#1127)
    machine("refuse")
    pool.retireAll()
    let beforeRefused = c.msgs.count
    c.send("while refused")
    spin(30, until: { c.run == nil && c.queue.isEmpty })
    let refusedMsg = c.msgs.dropFirst(beforeRefused).last?.text ?? ""
    machine("allow")
    machine("stop")
    pool.retireAll()
    let beforeStopped = c.msgs.count
    c.send("while stopped")
    spin(30, until: { c.run == nil && c.queue.isEmpty })
    let stoppedMsg = c.msgs.dropFirst(beforeStopped).last?.text ?? ""
    machine("start")
    pool.retireAll()
    check("chat: real ssh exit 255 reports auth failure on refused key and lost connection when host is down (#1127)",
          refusedMsg == "SSH authentication to \(host) failed (exit 255)."
          && stoppedMsg == "Lost the connection to \(host) (exit 255).",
          "refused='\(refusedMsg)' stopped='\(stoppedMsg)'")

    // 7d. Remote outbox tail: wake/roam restart terminates the old SSH tail immediately, bypasses the 15s reconnect backoff,
    // and replays overnight resolves/pings from the loopback host
    do {
        let ob = Core(session: -9103)
        let boxPath = "\(there)/.greenlight/outbox.jsonl"
        defer { ob.stopOutbox() }
        ob.tailOutbox(on: host, home: "\(there)/.greenlight")
        let initialUp = spin(10, until: { ob.outboxReplayed(host) && ob.outboxProc?.isRunning == true })
        let firstProc = ob.outboxProc
        let firstPid = firstProc?.processIdentifier ?? 0
        // Drop the live connection -> enters 15s backoff; append a ping while offline; restartRemoteOutbox recovers immediately
        machine("drop")
        let sawDrop = spin(8, until: { firstProc?.isRunning == false && !ob.serverConnected })
        if let fh = FileHandle(forWritingAtPath: boxPath) {
            fh.seekToEndOfFile()
            fh.write(Data((#"{"text":"ws-roam: arrived after drop?","key":"ws-roam"}"# + "\n").utf8))
            fh.closeFile()
        }
        let tDropRestart = Date()
        let restartedAfterDrop = ob.restartRemoteOutbox()
        let gotRoamPing = spin(8, until: { ob.waiting.contains { $0.key == "ws-roam" } && ob.outboxProc?.isRunning == true })
        let dropElapsed = Date().timeIntervalSince(tDropRestart)
        // Live tail on wake: restartRemoteOutbox kills the pre-wake SSH proc, spawns a new PID, and delivers new resolves promptly
        let liveProc = ob.outboxProc
        let livePid = liveProc?.processIdentifier ?? 0
        ob.outboxWoke()
        let restartedLive = ob.restartRemoteOutbox()
        let oldKilled = spin(5, until: { liveProc?.isRunning == false })
        let reconnectedNew = spin(8, until: { ob.outboxReplayed(host) && ob.outboxProc?.isRunning == true && ob.outboxProc?.processIdentifier != livePid })
        let coalescedLive = !ob.restartRemoteOutbox(minAge: 60)
        if let fh = FileHandle(forWritingAtPath: boxPath) {
            fh.seekToEndOfFile()
            fh.write(Data((#"{"resolve":"ws-roam","why":"merged"}"# + "\n").utf8))
            fh.closeFile()
        }
        let resolvedAfterWake = spin(8, until: { ob.questions.first { $0.key == "ws-roam" }?.answer == "(resolved: merged)" })
        check("ssh outbox: wake/roam restart terminates old SSH tail, bypasses 15s backoff, and replays pings/resolves promptly",
              initialUp && firstPid > 0 && sawDrop && restartedAfterDrop && gotRoamPing && dropElapsed < 10
              && restartedLive && oldKilled && reconnectedNew && coalescedLive && resolvedAfterWake,
              "up \(initialUp) drop \(sawDrop) afterDrop \(restartedAfterDrop) roam \(gotRoamPing) (\(String(format: "%.2fs", dropElapsed))) live \(restartedLive) killed \(oldKilled) new \(reconnectedNew) coal \(coalescedLive) resolved \(resolvedAfterWake)")
    }

    // 8. Setup: this checkout's backend, packed as a release packs it, onto the machine without one
    let link = "\(there)/.claude/skills/greenlight", fm = FileManager.default
    let checkout = (try? fm.destinationOfSymbolicLink(atPath: link)) ?? ""
    check("setup: loopback fixture starts with a skill symlink", !checkout.isEmpty, link)
    if !checkout.isEmpty {
        let out = NSTemporaryDirectory() + "greenlight-backend-\(getpid())"
        defer {
            _ = unlink(link)
            try? fm.createSymbolicLink(atPath: link, withDestinationPath: checkout)
            try? fm.removeItem(atPath: out)
        }
        var packArgs = ["python3", checkout + "/scripts/release.py", "backend", "--version", "main-1-abcdef0", "--out", out]
        if !fm.fileExists(atPath: checkout + "/.git") { packArgs.append("--worktree") }
        let packed = Subprocess.runBounded(exe: "/usr/bin/env", args: packArgs, timeout: 60)
        check("setup: release.py packs the backend archive", packed.exitCode == 0, packed.stderrTail)
        let ui = SetupState()
        ui.archive = URL(fileURLWithPath: out + "/greenlight-backend-main-1-abcdef0.tar.gz")
        ui.check(); spin(until: { ui.busy.isEmpty })
        check("setup: a host with a checkout keeps it", ui.facts?.installed == true && !ui.canInstall, "\(packed.stderrTail) \(String(describing: ui.facts)) \(ui.error) \(ui.detail)")
        _ = unlink(link)
        // Secondary host metrics probe must work over real SSH even when the remote host has no Greenlight installed (#1307)
        let probePoller = SecondaryHostMetricsPoller()
        probePoller.minInterval = 0
        var probedMetrics: [String: Any]?
        probePoller.onMetrics = { h, m in if h == host { probedMetrics = m } }
        probePoller.probe(host: host, force: true)
        spin(until: { probedMetrics != nil })
        let probedSnap = probedMetrics.flatMap { HostMetricsSnapshot(dict: $0) }
        check("secondaryMetrics: scriptless probe collects live CPU, RAM, and disk over real SSH without Greenlight installed (#1307)",
              probedSnap != nil && probedSnap?.cpu != nil && probedSnap?.mem != nil && probedSnap?.disk != nil,
              String(describing: probedMetrics))

        // Real SSH mux fallback followed by a hung fallback process: terminateHungProbes() must kill the live fallback and emit onProbeError without stale metrics (#1307)
        let machineDir = (log as NSString).deletingLastPathComponent
        let listenerPid = Int32((try? String(contentsOfFile: "\(machineDir)/pid", encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)) ?? "") ?? 0
        defer { if listenerPid > 0 { kill(listenerPid, SIGCONT) } }
        final class TrackingSSHExec: RemoteExecutor {
            let inner = SSHExecutor()
            let onFallbackSpawned: (Process) -> Void
            var replacedProcs = [Process]()
            init(onFallbackSpawned: @escaping (Process) -> Void) { self.onFallbackSpawned = onFallbackSpawned }
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                inner.run(remote, on: h, stdin: stdin, mux: mux, onFinish: onFinish)
            }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                inner.stream(remote, on: h, stdin: stdin, mux: mux, keepStdin: keepStdin,
                             onReplace: { p in
                                 self.onFallbackSpawned(p)
                                 self.replacedProcs.append(p)
                                 onReplace?(p)
                             },
                             onLine: onLine, onFinish: onFinish)
            }
        }
        let hungPoller = SecondaryHostMetricsPoller()
        let trackExec = TrackingSSHExec { _ in
            // Freeze sshd immediately on fallback spawn (before the fresh ssh completes KEX) so the direct fallback hangs reliably
            if listenerPid > 0 { kill(listenerPid, SIGSTOP) }
        }
        hungPoller.executor = trackExec
        hungPoller.minInterval = 0
        hungPoller.probeTimeout = 15
        var hungClock = Date(timeIntervalSince1970: 9000)
        hungPoller.now = { hungClock }
        var lateFallbackMetrics = 0
        var hungErrors = [String]()
        hungPoller.onMetrics = { _, _ in lateFallbackMetrics += 1 }
        hungPoller.onProbeError = { h in hungErrors.append(h) }
        _ = spin(until: warm)
        // lose-reply lets the command start over the warm mux, suppresses stdout, and drops the connection so ssh exits 255 (<3s, noOutput) -> SSHExecutor triggers direct fallback
        machine("lose-reply")
        hungPoller.probe(host: host, force: true)
        let sawFallback = spin(8, until: { !trackExec.replacedProcs.isEmpty })
        if sawFallback {
            let fallbackProc = trackExec.replacedProcs[0]
            let wasRunning = fallbackProc.isRunning
            hungClock = Date(timeIntervalSince1970: 9020)  // +20s > 15s probeTimeout
            hungPoller.terminateHungProbes()
            let killed = spin(5, until: { !fallbackProc.isRunning })
            if listenerPid > 0 { kill(listenerPid, SIGCONT) }
            spin(0.3, until: { false })
            check("secondaryMetrics: hung mux fallback over real SSH is killed by terminateHungProbes() and emits onProbeError without delivering metrics (#1307)",
                  listenerPid > 0 && wasRunning && killed && !fallbackProc.isRunning && lateFallbackMetrics == 0 && hungErrors == [host],
                  "listenerPid=\(listenerPid) wasRunning=\(wasRunning) killed=\(killed) running=\(fallbackProc.isRunning) late=\(lateFallbackMetrics) errors=\(hungErrors)")
        } else {
            if listenerPid > 0 { kill(listenerPid, SIGCONT) }
            hungPoller.stopAll()
            check("secondaryMetrics: mux fallback triggered over real SSH loopback (#1307)", false,
                  "no fallback process observed errors=\(hungErrors) late=\(lateFallbackMetrics)")
        }
        _ = spin(until: warm)
        ui.check(); spin(until: { ui.busy.isEmpty })
        ui.install(); spin(90, until: { ui.busy.isEmpty })
        let now = (try? fm.destinationOfSymbolicLink(atPath: link)) ?? ""
        check("setup: a host with no Greenlight gets the app's own, over ssh", ui.stage == .done && now.hasSuffix("/.greenlight/code/current")
              && fm.fileExists(atPath: link + "/scripts/greenlight.py") && fm.fileExists(atPath: "\(there)/.greenlight/last.json"), "\(ui.error) \(ui.detail) \(now)")
        ui.check(); spin(until: { ui.busy.isEmpty })
        let v = rpc("\(pyCmd(on: host))/update.py status")
        check("setup: and runs it from then on", ui.facts?.installed == true && v.out.joined().contains("main-1-abcdef0"), said(v))

        // 9. Either side updated first: the host refuses a command from an app it can't serve, and the app updates only what's older
        let made = out + "/greenlight-backend-main-2-abcdef0.tar.gz", mine = appProtocol, nextProto = mine + 1, told = onMisfit
        let next = Subprocess.runBounded(exe: "/usr/bin/env", args: ["python3", "-I", "-c", """
            import pathlib, sys, tarfile
            src, tmp, dst, proto = sys.argv[1:]
            tarfile.open(src).extractall(tmp, filter="data")
            root, = pathlib.Path(tmp).iterdir()
            (root / "PROTOCOLS").write_text((root / "PROTOCOLS").read_text() + proto + "\\n")
            (root / "VERSION").write_text("main-2-abcdef0\\n")
            with tarfile.open(dst, "w:gz") as t:
                t.add(root, "greenlight-main-2-abcdef0")
            """, ui.archive?.path ?? "", out + "/next", made, "\(nextProto)"], timeout: 60)
        var turnedDown = [String]()
        onMisfit = { turnedDown.append($0) }
        let trees = "\(pyCmd(on: host))/dash.py trees", fits = rpc(trees)
        appProtocol = nextProto
        let ahead = rpc(trees)
        ui.stage = .check; ui.check(); spin(until: { ui.busy.isEmpty })
        check("compat: a newer app gets no answer from an older host, and offers to update it", fits.result?.exitCode == 0 && ahead.result?.exitCode == misfit && ahead.out.isEmpty
              && turnedDown == [host] && ui.facts?.fit == .backendOld && ui.canInstall, "\(next.stderrTail) \(said(fits)) \(said(ahead)) \(turnedDown) \(String(describing: ui.facts))")
        ui.archive = URL(fileURLWithPath: made)
        ui.install(); spin(90, until: { ui.busy.isEmpty })
        let both = rpc(trees)
        appProtocol = mine
        let behind = rpc(trees)
        check("compat: once updated it serves the new app and the one before", ui.stage == .done && [both, behind].allSatisfy { $0.result?.exitCode == 0 },
              "\(ui.error) \(ui.detail) \(said(both)) \(said(behind))")
        appProtocol = 0
        let old = rpc(trees)
        ui.stage = .check; ui.check(); spin(until: { ui.busy.isEmpty })
        let expectedServes = Array(1...nextProto)
        check("compat: an app too old for the host is told to update, and leaves the host alone", old.result?.exitCode == misfit && ui.facts?.fit == .appOld && ui.facts?.serves == expectedServes && !ui.canInstall,
              "\(said(old)) \(String(describing: ui.facts))")
        appProtocol = mine; onMisfit = told
    }

    // 10. Real loopback outbox outage through grace, wake, and retryLostHosts recovery
    do {
        let savedNow = Core.outboxNow, savedGrace = Core.outboxGrace, savedPucks = c.pucks
        defer {
            c.stopOutbox()
            Core.outboxNow = savedNow
            Core.outboxGrace = savedGrace
            c.pucks = savedPucks
        }
        var clock = Date()
        Core.outboxNow = { clock }
        Core.outboxGrace = 30
        c.pucks = [["name": "ws-live", "state": "working", "_runHost": host]]
        c.lastBanner = nil
        c.tailOutbox(on: host, home: "\(there)/.greenlight")
        let started = spin(15, until: { c.lostHosts().isEmpty && c.connectingHosts().isEmpty })
        machine("stop")
        let droppedToConnecting = spin(15, until: { c.connectingHosts().count == 1 })
        let silentDuringGrace = c.lostHosts().isEmpty && c.lastBanner == nil
        clock = clock.addingTimeInterval(35)
        let lostState = c.hostLinkState()
        let markLost = menuBarMarkState(agentsWorking: true, bannerWaiting: 0, lost: !lostState.lost.isEmpty)
        let lostAfterGrace = lostState.lost.count == 1 && lostState.connecting.isEmpty
            && lostState.lost[0].name == host && lostState.lost[0].working == 1
            && markLost == .lost && c.lastBanner == nil
        c.outboxWoke()
        let wakeGrace = c.lostHosts().isEmpty && c.connectingHosts().count == 1
        clock = clock.addingTimeInterval(35)
        let lostAfterWake = c.lostHosts().count == 1 && c.connectingHosts().isEmpty
        machine("start")
        c.retryLostHosts()
        let recovered = spin(15, until: { c.lostHosts().isEmpty && c.connectingHosts().isEmpty })
        let markBack = menuBarMarkState(agentsWorking: true, bannerWaiting: 0, lost: !c.lostHosts().isEmpty)
        check("outbox loopback: real sshd stop moves through connecting grace to lost without a banner, honors wake grace, and recovers on retryLostHosts",
              started && droppedToConnecting && silentDuringGrace && lostAfterGrace && wakeGrace && lostAfterWake && recovered && markBack == .lit,
              "started=\(started) dropped=\(droppedToConnecting) grace=\(silentDuringGrace) lost=\(lostAfterGrace) wake=\(wakeGrace) afterWake=\(lostAfterWake) recovered=\(recovered) mark=\(markBack)")
    }

    c.modelFallbacks = keep
    pool.stopAll(); sshRpcMux = nil
    try? FileManager.default.removeItem(at: support)  // this process's own temp folder
    if let suite = uitestSuiteName { dropDomain(suite) }
    print(failed > 0 ? "FAILED \(failed)/\(total) ssh checks" : "ok  \(total)/\(total) ssh checks passed")
    exit(failed > 0 ? 1 : 0)
}
