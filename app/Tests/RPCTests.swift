import Foundation

/// Unit tests for structured RPCResult, pure noAnswer, DashCommand builder, Subprocess.runBounded,
/// RemoteExecutor/MockExecutor injection, and SelfTest --filter suite-skipping.
func runRPCUnitTests(check: (String, Bool) -> Void) {
    // 1. RPCResult parsing & usage-error detection
    let okRes = RPCResult(stdout: #"{"ok":true,"n":3}"#, stderrTail: "", exitCode: 0)
    check("rpc: RPCResult.succeeded and jsonObject() parse valid JSON",
          okRes.succeeded && !okRes.isUsageError && (okRes.jsonObject()?["n"] as? Int) == 3)

    let arrRes = RPCResult(stdout: #"[{"id":"a"},{"id":"b"}]"#, exitCode: 0)
    check("rpc: RPCResult.jsonArray() parses JSON array",
          arrRes.jsonArray()?.count == 2 && (arrRes.jsonArray()?[1]["id"] as? String) == "b")

    let usageStderr = "usage:\n    dash.py snapshot\n    dash.py task\n"
    let usageRes = RPCResult(stdout: "", stderrTail: usageStderr, exitCode: 1)
    let nonUsageRes = RPCResult(stdout: "", stderrTail: "boom", exitCode: 1)
    let rc2UsageRes = RPCResult(stdout: "", stderrTail: usageStderr, exitCode: 2)
    let sigUsageRes = RPCResult(stdout: "", stderrTail: usageStderr, exitCode: 1, terminatedBySignal: true)
    let sigZeroRes = RPCResult(stdout: "", stderrTail: "", exitCode: 0, terminatedBySignal: true)
    check("rpc: RPCResult detects dash.py usage error only on normal exit 1 and never marks signal exits succeeded",
          usageRes.isUsageError && !nonUsageRes.isUsageError && !rc2UsageRes.isUsageError
          && !sigUsageRes.isUsageError && !sigUsageRes.succeeded && sigUsageRes.terminatedBySignal
          && !sigZeroRes.succeeded && sigZeroRes.terminatedBySignal)

    // 2. Pure noAnswer(host:result:) (every caller uses RPCResult directly; no lossy exit-code wrapper)
    let oldHostMsg = noAnswer(host: "devbox", result: usageRes)
    let errHostMsg = noAnswer(host: "devbox", result: RPCResult(exitCode: 255))
    var deliveredUsageMsg = ""
    let runMock = MockExecutor { _, _, _ in usageRes }
    runMock.run("dash.py tree info /w/a", on: "devbox") { deliveredUsageMsg = noAnswer(host: "devbox", result: $0) }
    check("rpc: pure noAnswer(host:result:) formats out-of-date host and exit codes through RemoteExecutor.run",
          oldHostMsg.contains("devbox's Greenlight scripts are older than this app")
          && deliveredUsageMsg == oldHostMsg
          && errHostMsg == "devbox didn't answer (exit 255)")

    // 3. DashCommand builder
    let taskCmd = DashCommand.task("lifecycle-get", "acme/web's").command(on: "devbox")
    let fsCmd = DashCommand.fullsendConfig(model: "claude-opus-5-5", effort: "high").command(on: "local")
    let pageCmd = DashCommand.page("ws-1", fresh: true, quick: true, model: "m1", effort: "low").command(on: "devbox")
    let trCmd = DashCommand.transcript("ws-1", before: "100").command(on: "devbox")
    let treeCmd = DashCommand.tree("rm", path: "~/work/a b", force: true).command(on: "devbox")
    let streamCmd = DashCommand.stream(interval: 5, trees: true, env: "GREENLIGHT_STREAM_DELTA=1").command(on: "devbox")
    check("rpc: DashCommand builds quoted dash.py subcommands with pyCmd and shellPath",
          taskCmd.hasPrefix("\(pyCmd(on: "devbox"))/dash.py task 'lifecycle-get' ")
          && taskCmd.contains("acme/web")
          && fsCmd == "\(pyCmd(on: "local"))/dash.py fullsend config --model 'claude-opus-5-5' --effort 'high'"
          && pageCmd.contains("/dash.py page 'ws-1' --fresh --quick --model 'm1' --effort 'low'")
          && trCmd.contains("/dash.py transcript 'ws-1' --before '100'")
          && treeCmd.contains("/dash.py tree rm \"$HOME\"/'work/a b' --force")
          && streamCmd == "\(pyCmd(on: "devbox", env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees")

    // 4. Subprocess.runBounded built on PipeReader
    let echoRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "cat; echo errline >&2"], stdin: "hello bounded\n", timeout: 5)
    check("rpc: Subprocess.runBounded pipes stdin and captures stdout and stderrTail",
          echoRes.succeeded && echoRes.stdout == "hello bounded\n" && echoRes.stderrTail.contains("errline"))

    let failRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "echo bad >&2; exit 7"], timeout: 5)
    check("rpc: Subprocess.runBounded returns non-zero exitCode and stderrTail",
          failRes.exitCode == 7 && failRes.stderrTail.contains("bad"))

    let timeoutRes = Subprocess.runBounded(exe: "/bin/sleep", args: ["10"], timeout: 0.15)
    check("rpc: Subprocess.runBounded enforces timeout and returns -2",
          timeoutRes.exitCode == -2)

    let missingRes = Subprocess.runBounded(exe: "/nonexistent/greenlight-binary-xyz", args: [], timeout: 2)
    check("rpc: Subprocess.runBounded returns -1 on spawn failure",
          missingRes.exitCode == -1 && !missingRes.stderrTail.isEmpty)

    // 4b. ProcessSSH distinguishes uncaught signal termination (128 + signal, terminatedBySignal = true) from normal exits (#1129)
    let killRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "echo 'No space left on device' >&2; kill -KILL $$"], timeout: 5)
    let termRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "kill -TERM $$"], timeout: 5)
    let exit137Res = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "exit 137"], timeout: 5)
    check("rpc: Subprocess.runBounded reports 128+signal and terminatedBySignal for uncaught signals, distinct from normal exit 137",
          killRes.exitCode == 128 + SIGKILL && killRes.terminatedBySignal && !killRes.succeeded
          && killRes.stderrTail.contains("No space left on device")
          && termRes.exitCode == 128 + SIGTERM && termRes.terminatedBySignal
          && exit137Res.exitCode == 137 && !exit137Res.terminatedBySignal)

    do {
        let prevOverride = sshOverride
        sshOverride = nil
        defer { sshOverride = prevOverride }
        let sshEx = SSHExecutor()
        var sigKillOut: RPCResult?, sigHupOut: RPCResult?, normalErrOut: RPCResult?
        sshEx.stream("echo 'No space left on device' >&2; kill -KILL $$", on: "local", mux: false, onFinish: { sigKillOut = $0 })
        sshEx.run("printf 'usage:\\n    dash.py snapshot\\n' >&2; kill -HUP $$", on: "local", mux: false, onFinish: { sigHupOut = $0 })
        sshEx.stream("echo 'No space left on device' >&2; exit 1", on: "local", mux: false, onFinish: { normalErrOut = $0 })
        let deadline = Date().addingTimeInterval(5)
        while (sigKillOut == nil || sigHupOut == nil || normalErrOut == nil) && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        let killLost = sigKillOut.map { Core.lostText("local", $0.exitCode, stderrClass: Diag.classify($0.stderrTail), server: "local") } ?? ""
        let normalLost = normalErrOut.map { Core.lostText("local", $0.exitCode, stderrClass: Diag.classify($0.stderrTail), server: "local") } ?? ""
        check("rpc: SSHExecutor distinguishes uncaught signals from normal exits so signals stay lost-connection and never usage/disk errors",
              sigKillOut?.exitCode == 128 + SIGKILL && sigKillOut?.terminatedBySignal == true
              && killLost == "Lost the connection to this Mac (exit \(128 + SIGKILL))."
              && sigHupOut?.exitCode == 128 + SIGHUP && sigHupOut?.terminatedBySignal == true && sigHupOut?.isUsageError == false
              && normalErrOut?.exitCode == 1 && normalErrOut?.terminatedBySignal == false
              && normalLost == "This Mac's disk is full. Free some space and send again.")
    }

    // 5. RemoteExecutor / MockExecutor injection in RulesStore and Core (without touching sshOverride)
    let mock = MockExecutor { remote, _, _ in
        if remote.contains("task 'repos'") {
            return RPCResult(stdout: #"{"repos":[{"name":"alpha","path":"org/alpha"}]}"#, exitCode: 0)
        }
        if remote.contains("task 'bad-op'") {
            return RPCResult(stdout: "", stderrTail: usageStderr, exitCode: 1)
        }
        if remote.contains("fullsend config") {
            return RPCResult(stdout: #"{"ok":true,"model":"codex","effort":"medium"}"#, exitCode: 0)
        }
        return RPCResult(stdout: "{}", exitCode: 0)
    }
    let rs = RulesStore(hostSync: RepoHostSync(current: { [:] }, merge: { _ in }, update: { _, _, _ in }, remove: { _, _ in }), executor: mock)
    var gotRepos = false
    rs.call("repos", "-") { j in gotRepos = ((j["repos"] as? [[String: Any]])?.count ?? 0) == 1 }
    var hitErr = false
    rs.call("bad-op", "-", onError: { hitErr = true }) { _ in }
    check("rpc: RulesStore uses injected MockExecutor and pure noAnswer(host:result:) for usage errors",
          gotRepos && hitErr && rs.status.contains("Greenlight scripts are older than this app")
          && mock.calls.count == 2 && mock.calls[0].remote.contains("/dash.py task 'repos' '-'"))

    let coreMock = MockExecutor { remote, _, _ in
        if remote.contains("dash.py fullsend config") {
            return RPCResult(stdout: #"{"ok":true,"model":"codex","effort":"low"}"#, exitCode: 0)
        }
        return RPCResult(exitCode: 0)
    }
    let testCore = Core(session: -9091, executor: coreMock)
    testCore.fullSendConfig()
    check("rpc: Core uses injected MockExecutor and DashCommand for fullSendConfig",
          testCore.fsModel == "codex" && testCore.fsEffort == "low"
          && coreMock.calls.contains { $0.remote.contains("/dash.py fullsend config") })
    try? FileManager.default.removeItem(at: testCore.transcriptFile)
    try? FileManager.default.removeItem(at: testCore.questionsURL)

    // 5b. TelemetryStore refreshes live on ModelSelector launch, debounces sibling selectors,
    //     respects TTL, preserves state on failure, falls back on older hosts, and isolates --uitest catalogs
    var modelsExit: Int32 = 0
    var rejectRefreshFlag = false
    var modelsPayload = #"[{"id":"claude-opus-6","name":"Opus 6","harness":"claude","source":"live"}]"#
    let modelsMock = MockExecutor { remote, _, _ in
        if remote.contains("harness.py models --refresh") && rejectRefreshFlag {
            return RPCResult(stdout: "", stderrTail: "usage", exitCode: 2)
        }
        if remote.contains("harness.py models") {
            return RPCResult(stdout: modelsExit == 0 ? modelsPayload : "", exitCode: modelsExit)
        }
        return RPCResult(exitCode: 0)
    }
    let ts = TelemetryStore()
    let t0 = Date(timeIntervalSince1970: 2_000_000_000)
    ts.refreshModelsOnAppear(now: t0, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let firstLoaded = ts.modelDiscovery == .loaded && ts.availableModels.map(\.1) == ["claude-opus-6"]
        && ts.lastModelLoad == t0
        && modelsMock.calls.count == 1 && modelsMock.calls[0].remote.contains("harness.py models --refresh")
    ts.refreshModelsOnAppear(now: t0.addingTimeInterval(2), using: modelsMock)  // within debounce: skipped
    let debounced = modelsMock.calls.count == 1
    // Past debounce window refreshes again (exact boundary from t0)
    let t1 = t0.addingTimeInterval(TelemetryStore.modelAppearDebounce + 1)
    ts.refreshModelsOnAppear(now: t1, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let refreshedAgain = modelsMock.calls.count == 2 && modelsMock.calls[1].remote.contains("harness.py models --refresh")
    // Backward clock skew (now < lastModelLoad) must not stall refresh
    let tSkew = t1.addingTimeInterval(-10)
    ts.refreshModelsOnAppear(now: tSkew, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let clockSkewRecovered = modelsMock.calls.count == 3
    // Non-force loadModels skips before modelRefreshTTL and reloads (without --refresh) at/after TTL
    ts.loadModels(force: false, now: tSkew.addingTimeInterval(TelemetryStore.modelRefreshTTL - 10), using: modelsMock)
    let ttlSkipped = modelsMock.calls.count == 3
    ts.loadModels(force: false, now: tSkew.addingTimeInterval(TelemetryStore.modelRefreshTTL + 1), using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let ttlReloaded = modelsMock.calls.count == 4
        && modelsMock.calls[3].remote.contains("harness.py models")
        && !modelsMock.calls[3].remote.contains("--refresh")
    // Failure after prior load preserves .loaded, availableModels, and modelSources
    modelsExit = 1
    ts.loadModels(force: true, now: t1.addingTimeInterval(TelemetryStore.modelRefreshTTL + 20), using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let keptOnError = ts.modelDiscovery == .loaded && ts.availableModels.map(\.1) == ["claude-opus-6"]
        && ts.modelSources["claude-opus-6"] == "live"
    // Initial failure (never loaded) transitions to .failed
    let tsFail = TelemetryStore()
    tsFail.loadModels(force: true, now: t0, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let initialFailed = tsFail.modelDiscovery == .failed
    // Older remote host exiting 2 on `--refresh` falls back cleanly to plain `harness.py models`
    modelsExit = 0
    rejectRefreshFlag = true
    modelsPayload = #"[{"id":"claude-opus-5","name":"Opus 5","harness":"claude","source":"cached"}]"#
    let tsOld = TelemetryStore()
    tsOld.refreshModelsOnAppear(now: t0, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.08))
    let olderHostFallback = tsOld.modelDiscovery == .loaded && tsOld.availableModels.map(\.1) == ["claude-opus-5"]
        && modelsMock.calls.suffix(2).map(\.remote).allSatisfy { $0.contains("harness.py models") }
        && modelsMock.calls[modelsMock.calls.count - 2].remote.contains("--refresh")
        && !modelsMock.calls[modelsMock.calls.count - 1].remote.contains("--refresh")
    rejectRefreshFlag = false
    // --uitest injected catalog stays protected even when lastModelLoad is already non-nil and past debounce/TTL
    let preInjectCount = modelsMock.calls.count
    ts.uitestCatalogInjected = true
    ts.availableModels.append(("Injected Long", "injected-long"))
    let tFuture = (ts.lastModelLoad ?? t1).addingTimeInterval(TelemetryStore.modelRefreshTTL + 100)
    ts.refreshModelsOnAppear(now: tFuture, using: modelsMock)
    ts.loadModels(force: false, now: tFuture, using: modelsMock)
    let uitestProtected = modelsMock.calls.count == preInjectCount
        && ts.availableModels.contains { $0.1 == "injected-long" }
    // In-flight `.loading` guard: force during non-force queues one follow-up refresh; duplicate force is deduplicated
    let tsRace = TelemetryStore()
    let preRaceCount = modelsMock.calls.count
    tsRace.loadModels(force: false, now: t0, using: modelsMock)
    tsRace.refreshModelsOnAppear(now: t0, using: modelsMock)  // queued because non-force load is in flight
    RunLoop.main.run(until: Date().addingTimeInterval(0.08))
    let raceQueued = modelsMock.calls.count == preRaceCount + 2
        && !modelsMock.calls[preRaceCount].remote.contains("--refresh")
        && modelsMock.calls[preRaceCount + 1].remote.contains("--refresh")
    let tsDedup = TelemetryStore()
    let preDedupCount = modelsMock.calls.count
    tsDedup.refreshModelsOnAppear(now: t0, using: modelsMock)
    tsDedup.refreshModelsOnAppear(now: t0, using: modelsMock)  // already force-loading: ignored
    RunLoop.main.run(until: Date().addingTimeInterval(0.08))
    let forceDeduped = modelsMock.calls.count == preDedupCount + 1
    check("rpc: TelemetryStore refreshes on launch, debounces, honors TTL, keeps state on failure, falls back on old hosts, guards in-flight, and protects uitest",
          firstLoaded && debounced && clockSkewRecovered && refreshedAgain && ttlSkipped && ttlReloaded
          && keptOnError && initialFailed && olderHostFallback && uitestProtected && raceQueued && forceDeduped)

    // 6. SelfTest --filter suite-skipping selection logic
    var ran = [String]()
    let sampleSuites: [(name: String, run: () -> Void)] = [
        ("inbox", { ran.append("inbox") }),
        ("desk", { ran.append("desk") }),
        ("glance-offline", { ran.append("glance-offline") }),
        ("glance-render", { ran.append("glance-render") }),
    ]
    let allSel = selectUnitTestSuites(sampleSuites, filter: nil)
    let glanceSel = selectUnitTestSuites(sampleSuites, filter: "glance")
    let checkSel = selectUnitTestSuites(sampleSuites, filter: "some-specific-check-label")
    for s in glanceSel.selected { s.run() }
    check("rpc: selectUnitTestSuites skips non-matching suites on suite match and falls back to check filter otherwise",
          allSel.selected.count == 4 && !allSel.filterChecks
          && glanceSel.selected.map(\.name) == ["glance-offline", "glance-render"] && !glanceSel.filterChecks
          && ran == ["glance-offline", "glance-render"]
          && checkSel.selected.count == 4 && checkSel.filterChecks)
}
