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
    check("rpc: RPCResult detects dash.py usage error only on exit 1 with usage listing",
          usageRes.isUsageError && !nonUsageRes.isUsageError && !rc2UsageRes.isUsageError)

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

    // 5b. TelemetryStore refreshes live on ModelSelector launch and debounces sibling selectors
    let modelsMock = MockExecutor { remote, _, _ in
        if remote.contains("harness.py models") {
            return RPCResult(stdout: #"[{"id":"claude-opus-6","name":"Opus 6","harness":"claude","source":"live"}]"#, exitCode: 0)
        }
        return RPCResult(exitCode: 0)
    }
    let ts = TelemetryStore()
    let t0 = Date(timeIntervalSince1970: 2_000_000_000)
    ts.refreshModelsOnAppear(now: t0, using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let firstLoaded = ts.modelDiscovery == .loaded && ts.availableModels.map(\.1) == ["claude-opus-6"]
        && modelsMock.calls.count == 1 && modelsMock.calls[0].remote.contains("harness.py models --refresh")
    ts.lastModelLoad = t0
    ts.refreshModelsOnAppear(now: t0.addingTimeInterval(2), using: modelsMock)  // within debounce: skipped
    let debounced = modelsMock.calls.count == 1
    ts.refreshModelsOnAppear(now: t0.addingTimeInterval(TelemetryStore.modelAppearDebounce + 1), using: modelsMock)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    let refreshedAgain = modelsMock.calls.count == 2 && modelsMock.calls[1].remote.contains("harness.py models --refresh")
    check("rpc: TelemetryStore refreshes models on selector launch and debounces sibling mounts",
          firstLoaded && debounced && refreshedAgain)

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
