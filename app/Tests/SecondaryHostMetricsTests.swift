import AppKit
import Foundation
import WebKit

func runSecondaryHostMetricsTests(check: (String, Bool) -> Void) {
    // 1. Linux parsing: first sample (load1 + mem + swap + disk, no cpu.pct yet) and second sample (cpu.pct delta)
    do {
        let linux1 = """
        OS:Linux
        CORES:8
        LOAD:3.20 2.10 1.80 2/412 9876
        STAT:cpu  1000 0 500 8500 0 0 0 0 0 0
        MEM:MemTotal: 33554432
        MEM:MemAvailable: 5872025
        MEM:SwapTotal: 8388608
        MEM:SwapFree: 7130317
        DISK:/dev/nvme0n1p2 524288000 471859200 52428800 90% /home
        """
        let p1 = SecondaryHostMetrics.parse(linux1, prevCpu: nil, now: 1000)
        let s1 = p1.flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: Linux 1st sample parses load, RAM, swap, disk without cpu.pct",
              s1 != nil && s1?.cpu?.pct == nil && s1?.cpu?.load1 == 3.2 && s1?.cpu?.cores == 8
              && s1?.mem?.totalGb == 32.0 && s1?.mem?.level == .warn
              && s1?.swap?.totalGb == 8.0 && s1?.swap?.level == .ok
              && s1?.disk?.totalGb == 500.0 && s1?.disk?.freeGb == 50.0 && s1?.disk?.level == .warn
              && s1?.level == .warn && s1?.reasons == ["ram", "disk"]
              && p1?.cpuSample == SecondaryHostMetrics.CpuSample(idle: 8500, total: 10000, ts: 1000))

        // 2nd sample 10s later: +960 busy, +40 idle -> 96.0% CPU (critical)
        let linux2 = """
        OS:Linux
        CORES:8
        LOAD:6.40 4.00 2.00 5/420 9900
        STAT:cpu  1660 0 800 8540 0 0 0 0 0 0
        MEM:MemTotal: 33554432
        MEM:MemAvailable: 16777216
        MEM:SwapTotal: 0
        DISK:/dev/nvme0n1p2 524288000 209715200 314572800 40% /home
        """
        let p2 = SecondaryHostMetrics.parse(linux2, prevCpu: p1?.cpuSample, now: 1010)
        let s2 = p2.flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: Linux 2nd sample computes CPU delta % and handles zero swap",
              s2?.cpu?.pct == 96.0 && s2?.cpu?.level == .critical
              && s2?.mem?.pct == 50.0 && s2?.mem?.level == .ok
              && s2?.swap?.totalGb == 0.0 && s2?.swap?.level == .ok
              && s2?.disk?.pct == 40.0 && s2?.level == .critical && s2?.reasons == ["cpu"])

        // Stale prevCpu (>600s) is ignored rather than producing bogus CPU %
        let pStale = SecondaryHostMetrics.parse(linux2, prevCpu: p1?.cpuSample, now: 2000)
        let sStale = pStale.flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: stale Linux CPU prev sample (>600s) yields nil pct",
              sStale?.cpu?.pct == nil && sStale?.cpu?.load1 == 6.4)

        // Older Linux /proc/meminfo without MemAvailable falls back to MemFree + Buffers + Cached
        let linuxNoAvail = """
        OS:Linux
        CORES:4
        LOAD:0.50 0.40 0.30
        MEM:MemTotal: 16777216
        MEM:MemFree: 4194304
        MEM:Buffers: 2097152
        MEM:Cached: 2097152
        """
        let sNoAvail = SecondaryHostMetrics.parse(linuxNoAvail, now: 1000).flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: Linux meminfo without MemAvailable falls back to Free+Buffers+Cached",
              sNoAvail?.mem?.usedGb == 8.0 && sNoAvail?.mem?.totalGb == 16.0 && sNoAvail?.mem?.pct == 50.0)
    }

    // 2. macOS (Darwin) parsing, pressure-capped swap, and spaced df paths
    do {
        let darwinNormalPressure = """
        OS:Darwin
        CORES:12
        LOAD:{ 3.15 2.40 1.95 }
        MEMBYTES:34359738368
        SWAP:total = 20480.00M  used = 19456.00M  free = 1024.00M  (encrypted)
        PRESSURE:1
        VM:Mach Virtual Memory Statistics: (page size of 16384 bytes)
        VM:Pages active:                                524288.
        VM:Pages wired down:                            262144.
        VM:Pages occupied by compressor:                262144.
        DISK://nas/My Share 524288000 104857600 419430400 20% /Volumes/My Drive
        """
        let sNorm = SecondaryHostMetrics.parse(darwinNormalPressure, now: 1000).flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: Darwin parses load, vm_stat 16K pages, pressure-capped swap, and spaced df paths",
              sNorm?.cpu?.load1 == 3.15 && sNorm?.cpu?.cores == 12
              && sNorm?.mem?.usedGb == 16.0 && sNorm?.mem?.totalGb == 32.0 && sNorm?.mem?.pct == 50.0
              && sNorm?.swap?.totalGb == 20.0 && sNorm?.swap?.pct == 95.0 && sNorm?.swap?.level == .ok
              && sNorm?.disk?.totalGb == 500.0 && sNorm?.disk?.freeGb == 400.0 && sNorm?.disk?.pct == 20.0
              && sNorm?.level == .ok)

        let darwinWarnPressure = darwinNormalPressure.replacingOccurrences(of: "PRESSURE:1", with: "PRESSURE:2")
        let sWarn = SecondaryHostMetrics.parse(darwinWarnPressure, now: 1000).flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: Darwin pressure=2 caps critical swap to warn",
              sWarn?.swap?.level == .warn && sWarn?.level == .warn && sWarn?.reasons == ["swap"])
    }

    // 3. Generic POSIX fallback (UPTIME + DISK) and invalid/empty output
    do {
        let bsd = """
        OS:FreeBSD
        CORES:4
        UPTIME: 14:22  up 5 days,  3:10, 2 users, load averages: 1.45, 1.10, 0.90
        DISK:/dev/ada0p2 104857600 52428800 52428800 50% /
        """
        let sBsd = SecondaryHostMetrics.parse(bsd, now: 1000).flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: generic POSIX parses uptime load1 and disk",
              sBsd?.cpu?.load1 == 1.45 && sBsd?.cpu?.cores == 4 && sBsd?.disk?.totalGb == 100.0 && sBsd?.disk?.freeGb == 50.0)
        check("secondaryMetrics: empty or garbage probe output returns nil",
              SecondaryHostMetrics.parse("", now: 1000) == nil && SecondaryHostMetrics.parse("Permission denied", now: 1000) == nil)

        // Extreme numeric overflow in LOAD or Darwin SWAP drops only the bad field instead of poisoning JSONSerialization
        let memBytes16GiB = UInt64(16) * 1024 * 1024 * 1024
        let overflowOut = """
        OS:Darwin
        CORES:4
        LOAD:1e308 0.5 0.5
        MEMBYTES:\(memBytes16GiB)
        SWAP:total = \(String(repeating: "9", count: 310))T  used = \(String(repeating: "9", count: 310))T
        VM:Mach Virtual Memory Statistics: (page size of 4096 bytes)
        VM:Pages active: 1048576.
        DISK:/dev/disk1 209715200 104857600 104857600 50% /
        """
        let overflowParsed = SecondaryHostMetrics.parse(overflowOut, now: 1000)
        check("secondaryMetrics: non-finite Double overflow drops only malformed fields and stays JSON-valid",
              overflowParsed != nil && JSONSerialization.isValidJSONObject(overflowParsed!.metrics)
              && overflowParsed?.metrics["cpu"] == nil && overflowParsed?.metrics["swap"] == nil
              && overflowParsed?.metrics["mem"] != nil && overflowParsed?.metrics["disk"] != nil)

        // Custom Thresholds can be constructed and applied
        var custom = SecondaryHostMetrics.Thresholds()
        custom.diskWarnPct = 40.0
        let sCustom = SecondaryHostMetrics.parse(bsd, now: 1000, thresholds: custom).flatMap { HostMetricsSnapshot(dict: $0.metrics) }
        check("secondaryMetrics: custom Thresholds are constructible and applied",
              sCustom?.disk?.level == .warn && sCustom?.level == .warn)
    }

    // 4. openSecondaryHosts filtering (local primary vs remote primary, closed panes excluded)
    do {
        let wsMap: [String: String] = [
            "0:1": "/w/repo",
            "0:2": "@local",
            "0:3": "@devbox",
            "0:4": "@gpu",
            "0:5": "@gpu",
            "0:6": "@staging",
            "0:7": "@closed-host",
        ]
        let active: Set<String> = ["0:1", "0:2", "0:3", "0:4", "0:5", "0:6"]
        let withRemotePrimary = SecondaryHostMetrics.openSecondaryHosts(ptyWs: wsMap, activePaneIds: active, primaryHost: "devbox")
        let withLocalPrimary = SecondaryHostMetrics.openSecondaryHosts(ptyWs: wsMap, activePaneIds: active, primaryHost: "local")
        check("secondaryMetrics: openSecondaryHosts excludes primary, local, and exited panes",
              withRemotePrimary == ["gpu", "staging"] && withLocalPrimary == ["devbox", "gpu", "staging"])
    }

    // 5. resolveHostPaths(for:) resolves secondary remote hosts to ~/.claude/skills/greenlight, never primary checkout path
    do {
        let secWhenLocal = resolveHostPaths(for: "gpu", defaultHost: "local", home: "~/.greenlight", code: "/opt/local-checkout")
        let secWhenRemote = resolveHostPaths(for: "gpu", defaultHost: "devbox", home: "/srv/gl-home", code: "/srv/gl-code")
        let primWhenRemote = resolveHostPaths(for: "devbox", defaultHost: "devbox", home: "/srv/gl-home", code: "/srv/gl-code")
        check("secondaryMetrics: resolveHostPaths uses remote default skill path for secondary hosts, keeping primary host path",
              secWhenLocal.home == "~/.greenlight" && secWhenLocal.code == localSkill
              && secWhenRemote.home == "~/.greenlight" && secWhenRemote.code == localSkill
              && primWhenRemote.home == "/srv/gl-home" && primWhenRemote.code == "/srv/gl-code")
    }

    // 6. SecondaryHostMetricsPoller: dedup, minInterval, CPU delta, superseded/stopped callback discard, mux onReplace tracking, onProbeError
    do {
        final class ScriptedExec: RemoteExecutor {
            struct PendingStream {
                let host: String
                let proc: Process
                let onReplace: ((Process) -> Void)?
                let onLine: (String) -> Void
                let onFinish: (RPCResult) -> Void
                func deliver(stdout: String, exitCode: Int32 = 0, stderr: String = "") {
                    for line in stdout.split(separator: "\n", omittingEmptySubsequences: false) where !line.isEmpty {
                        onLine(String(line))
                    }
                    onFinish(RPCResult(stdout: "", stderrTail: stderr, exitCode: exitCode))
                }
            }
            var calls = [(host: String, cmd: String)]()
            var pending = [PendingStream]()
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                Process()
            }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                let p = Process()
                calls.append((h, remote))
                pending.append(PendingStream(host: h, proc: p, onReplace: onReplace, onLine: onLine, onFinish: onFinish))
                return p
            }
        }
        let exec = ScriptedExec()
        let poller = SecondaryHostMetricsPoller()
        poller.executor = exec
        poller.minInterval = 10
        poller.probeTimeout = 15
        var clock = Date(timeIntervalSince1970: 5000)
        poller.now = { clock }
        var delivered = [(String, [String: Any])]()
        var errors = [String]()
        poller.onMetrics = { h, m in delivered.append((h, m)) }
        poller.onProbeError = { h in errors.append(h) }

        poller.probe(host: "gpu")
        poller.probe(host: "gpu")  // deduplicated while in-flight
        check("secondaryMetrics: poller deduplicates concurrent in-flight probes for same host", exec.calls.count == 1 && exec.calls[0].host == "gpu")

        let out1 = "OS:Linux\nCORES:4\nLOAD:1.00 0.90 0.80\nSTAT:cpu 200 0 100 700 0\nMEM:MemTotal: 8388608\nMEM:MemAvailable: 4194304\n"
        exec.pending.removeFirst().deliver(stdout: out1)
        check("secondaryMetrics: poller delivers parsed 1st sample",
              delivered.count == 1 && delivered[0].0 == "gpu" && HostMetricsSnapshot(dict: delivered[0].1)?.mem?.totalGb == 8.0)

        // Within minInterval (5s < 10s): skipped unless force: true
        clock = Date(timeIntervalSince1970: 5005)
        poller.probe(host: "gpu")
        check("secondaryMetrics: poller enforces minInterval between probes", exec.calls.count == 1)

        // After minInterval (15s >= 10s): runs 2nd probe and computes CPU delta %
        clock = Date(timeIntervalSince1970: 5015)
        poller.probe(host: "gpu")
        let out2 = "OS:Linux\nCORES:4\nLOAD:2.00 1.20 1.00\nSTAT:cpu 500 0 200 1300 0\nMEM:MemTotal: 8388608\nMEM:MemAvailable: 4194304\n"
        exec.pending.removeFirst().deliver(stdout: out2)
        let snap2 = delivered.last.flatMap { HostMetricsSnapshot(dict: $0.1) }
        check("secondaryMetrics: poller computes Linux CPU delta % across sequential polls",
              exec.calls.count == 2 && delivered.count == 2 && snap2?.cpu?.pct == 40.0)

        // Hung probe past probeTimeout is replaced; superseded late callback MUST be discarded without corrupting prevCpu or publishing stale metrics
        clock = Date(timeIntervalSince1970: 5030)
        poller.probe(host: "gpu")
        let hung = exec.pending.removeFirst()
        clock = Date(timeIntervalSince1970: 5050)  // +20s > 15s probeTimeout
        poller.probe(host: "gpu")
        let fresh = exec.pending.removeFirst()
        fresh.deliver(stdout: "", exitCode: 255, stderr: "ssh timeout")
        hung.deliver(stdout: out1, exitCode: 0)  // superseded probe completing late must be ignored
        // Next successful probe computes CPU delta against out2 (total=2000), NOT out1 (total=1000)
        clock = Date(timeIntervalSince1970: 5065)
        poller.probe(host: "gpu")
        let out3 = "OS:Linux\nCORES:4\nLOAD:1.50 1.20 1.00\nSTAT:cpu 1000 0 200 1800 0\nMEM:MemTotal: 8388608\nMEM:MemAvailable: 4194304\n"
        exec.pending.removeFirst().deliver(stdout: out3)
        let snap3 = delivered.last.flatMap { HostMetricsSnapshot(dict: $0.1) }
        check("secondaryMetrics: superseded probe callback is discarded, failed probe calls onProbeError, and prevCpu stays intact",
              exec.calls.count == 5 && delivered.count == 3 && errors == ["gpu"] && snap3?.cpu?.pct == 50.0)

        // Mux fallback replacement process is tracked and terminated by terminateHungProbes / stopAll, and late callback after stopAll is ignored
        clock = Date(timeIntervalSince1970: 5080)
        poller.probe(host: "gpu")
        let muxProbe = exec.pending.removeFirst()
        let fallbackProc = Process()
        fallbackProc.executableURL = URL(fileURLWithPath: "/bin/sleep")
        fallbackProc.arguments = ["30"]
        try? fallbackProc.run()
        let fallbackStarted = fallbackProc.isRunning
        muxProbe.onReplace?(fallbackProc)
        clock = Date(timeIntervalSince1970: 5100)  // +20s > 15s probeTimeout
        poller.terminateHungProbes()
        fallbackProc.waitUntilExit()
        muxProbe.deliver(stdout: out1)  // callback after terminateHungProbes must be ignored
        check("secondaryMetrics: mux fallback replacement process is killed on terminateHungProbes and notifies onProbeError",
              fallbackStarted && !fallbackProc.isRunning && delivered.count == 3 && errors == ["gpu", "gpu"])

        // Late onReplace arriving AFTER stopAll() kills the orphaned fallback process immediately
        clock = Date(timeIntervalSince1970: 5120)
        poller.probe(host: "gpu")
        let stoppedProbe = exec.pending.removeFirst()
        poller.stopAll()
        let lateFallback = Process()
        lateFallback.executableURL = URL(fileURLWithPath: "/bin/sleep")
        lateFallback.arguments = ["30"]
        try? lateFallback.run()
        let lateStarted = lateFallback.isRunning
        stoppedProbe.onReplace?(lateFallback)
        lateFallback.waitUntilExit()
        stoppedProbe.deliver(stdout: out1)
        check("secondaryMetrics: stopAll discards late callbacks and immediately terminates late mux fallbacks",
              lateStarted && !lateFallback.isRunning && delivered.count == 3)
    }

    // 7. DashboardStreamCoordinator: askBridgeMetrics, error/stale transitions, ready-bridge exclusion, and async publishTrees/flushDirtyWebs race reconciliation
    do {
        final class SyncExec: RemoteExecutor {
            var hosts = [String]()
            var stdout: String
            var exitCode: Int32 = 0
            init(stdout: String) { self.stdout = stdout }
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                Process()
            }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                hosts.append(h)
                for line in stdout.split(separator: "\n", omittingEmptySubsequences: false) where !line.isEmpty {
                    onLine(String(line))
                }
                onFinish(RPCResult(stdout: "", stderrTail: "", exitCode: exitCode))
                return Process()
            }
        }
        let testApp = App()
        let coord = testApp.dashStream
        let exec = SyncExec(stdout: "OS:Linux\nCORES:8\nLOAD:2.50 1.50 1.00\nMEM:MemTotal: 16777216\nMEM:MemAvailable: 2097152\nDISK:/dev/vda1 209715200 104857600 104857600 50% /\n")
        coord.secondaryMetrics.executor = exec
        coord.secondaryMetrics.minInterval = 0
        coord.lastTreesObj = ["trees": [[String: Any]](), "listOk": true]
        let secondaryName = host == "gpu-sec" ? "gpu-sec2" : "gpu-sec"
        testApp.ptyWs["0:1"] = "@" + secondaryName
        testApp.ptys["0:1"] = Pty()

        // First probe fails before any reading -> records error: true (ignored by HostMetricsSnapshot / Core)
        exec.exitCode = 255
        coord.askBridgeMetrics()
        let errEntry = coord.bridgeHostMetrics[secondaryName]
        check("secondaryMetrics: initial probe failure records error status without polluting Core snapshot",
              (errEntry?["error"] as? Bool) == true && testApp.greenlight.hostMetrics[secondaryName] == nil)

        // Probe succeeds -> replaces error with live metrics across bridgeHostMetrics, lastTreesObj, and Core
        exec.exitCode = 0
        coord.askBridgeMetrics()
        let stored = coord.bridgeHostMetrics[secondaryName].flatMap { HostMetricsSnapshot(dict: $0) }
        let treesHm = (coord.lastTreesObj?["hostMetrics"] as? [String: [String: Any]])?[secondaryName]
        let coreSnap = testApp.greenlight.hostMetrics[secondaryName]
        check("secondaryMetrics: askBridgeMetrics probes open secondary host and propagates to bridgeHostMetrics, lastTreesObj, and Core",
              exec.hosts == [secondaryName, secondaryName] && stored?.level == .warn && stored?.reasons == ["ram"]
              && (coord.bridgeHostMetrics[secondaryName]?["error"] == nil) && (coord.bridgeHostMetrics[secondaryName]?["stale"] == nil)
              && treesHm != nil && coreSnap?.mem?.totalGb == 16.0 && coreSnap?.disk?.freeGb == 100.0)

        // Subsequent probe failure after a reading -> marks existing metrics stale: true; recovery clears stale
        exec.exitCode = 255
        coord.askBridgeMetrics()
        let markedStale = (coord.bridgeHostMetrics[secondaryName]?["stale"] as? Bool) == true
        exec.exitCode = 0
        coord.askBridgeMetrics()
        let clearedStale = coord.bridgeHostMetrics[secondaryName]?["stale"] == nil
        check("secondaryMetrics: probe failure after reading marks metrics stale and subsequent success clears stale",
              markedStale && clearedStale)

        // Async publishTrees() race: reconciles fresher bridgeHostMetrics, preserves fresh primary fromTrees over frozen bridgeHostMetrics,
        // and drops secondary error keys cleared by probeSecondaryHostMetrics mid-encode
        coord.asyncPublish = true
        let primaryKey = isLocalHost(host) ? "local" : host
        coord.bridgeHostMetrics[primaryKey] = ["level": "ok", "reasons": [], "ts": 50, "mem": ["used_gb": 2.0, "total_gb": 16.0, "pct": 12.5, "level": "ok"]]
        coord.serverTreesObj = [
            "trees": [[String: Any]](),
            "listOk": true,
            "hostMetrics": ["level": "warn", "reasons": ["ram"], "ts": 150, "mem": ["used_gb": 13.0, "total_gb": 16.0, "pct": 81.25, "level": "warn"]],
        ]
        coord.initialServerTreesDone = true
        coord.bridgeHostMetrics[secondaryName] = ["level": "ok", "reasons": [], "ts": 100, "mem": ["used_gb": 4.0, "total_gb": 16.0, "pct": 25.0, "level": "ok"]]
        let clearedHost = "gpu-err-retry"
        coord.bridgeHostMetrics[clearedHost] = ["error": true, "ts": 99]
        coord.publishTrees()  // dispatches async encode on streamParseQ with secondary=25% and clearedHost=error
        // Mid-encode: deliver fresher metrics for secondaryName AND clear error for clearedHost
        coord.receiveBridgeHostMetrics(secondaryName, ["level": "critical", "reasons": ["ram"], "ts": 200, "mem": ["used_gb": 15.0, "total_gb": 16.0, "pct": 93.75, "level": "critical"]])
        _ = coord.clearSecondaryHostError(clearedHost)
        let deadline = Date().addingTimeInterval(3.0)
        while coord.lastTreesJSON == nil && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        let treesHmMap = coord.lastTreesObj?["hostMetrics"] as? [String: [String: Any]]
        let publishedSnap = treesHmMap?[secondaryName].flatMap { HostMetricsSnapshot(dict: $0) }
        let primarySnap = treesHmMap?[primaryKey].flatMap { HostMetricsSnapshot(dict: $0) }
        let jsonHm = coord.lastTreesJSON?.text.data(using: .utf8)
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            .flatMap { $0["hostMetrics"] as? [String: [String: Any]] }
        let jsonSnap = jsonHm?[secondaryName].flatMap { HostMetricsSnapshot(dict: $0) }
        let jsonPrimary = jsonHm?[primaryKey].flatMap { HostMetricsSnapshot(dict: $0) }
        coord.asyncPublish = false
        check("secondaryMetrics: async publishTrees reconciles fresher bridgeHostMetrics, preserves fresh primary fromTrees, and drops cleared error keys",
              publishedSnap?.level == .critical && publishedSnap?.mem?.pct == 93.75
              && jsonSnap?.level == .critical && jsonSnap?.mem?.pct == 93.75
              && primarySnap?.mem?.pct == 81.25 && jsonPrimary?.mem?.pct == 81.25
              && treesHmMap?[clearedHost] == nil && jsonHm?[clearedHost] == nil)

        // Ready-bridge exclusion: askBridgeMetrics skips scriptless probing for secondary hosts served by a ready TermBridge
        let readyHost = host == "gpu-ready" ? "gpu-ready2" : "gpu-ready"
        testApp.ptyWs["0:2"] = "@" + readyHost
        testApp.ptys["0:2"] = Pty()
        testApp.termBridge.registerReadyBridgeForTesting(host: readyHost, onSend: { _ in })
        let callsBeforeReady = exec.hosts.count
        coord.askBridgeMetrics()
        let probedDuringReady = Array(exec.hosts.dropFirst(callsBeforeReady))
        check("secondaryMetrics: askBridgeMetrics skips scriptless probe for secondary host with a ready TermBridge",
              probedDuringReady == [secondaryName] && !probedDuringReady.contains(readyHost))
        testApp.ptys.removeValue(forKey: "0:2")
        testApp.ptyWs.removeValue(forKey: "0:2")

        // openPane lifecycle: secondaryPaneDidStart clears error + cooldown so secondaryPaneDidProduceOutput probes immediately inside minInterval;
        // secondaryPaneDidExit marks stale ONLY when exit code == 255 AND it was the last active pane on that secondary host
        var testClock = Date(timeIntervalSince1970: 8000)
        coord.secondaryMetrics.now = { testClock }
        coord.secondaryMetrics.minInterval = 30
        coord.bridgeHostMetrics.removeValue(forKey: secondaryName)
        exec.exitCode = 255
        coord.probeSecondaryHostMetrics(secondaryName, force: true)  // fails -> records error: true, lastProbedAt = 8000
        let errAfterFail = (coord.bridgeHostMetrics[secondaryName]?["error"] as? Bool) == true
        testClock = Date(timeIntervalSince1970: 8002)  // +2s < 30s minInterval
        exec.exitCode = 0
        let callsBeforeErrClear = exec.hosts.count
        testApp.secondaryPaneDidStart(host: secondaryName)            // clears error AND cooldown before first output
        let errClearedBeforeOutput = coord.bridgeHostMetrics[secondaryName] == nil
        testApp.secondaryPaneDidProduceOutput(host: secondaryName)    // default force: false, must still probe immediately!
        let clearedAndProbed = exec.hosts.count == callsBeforeErrClear + 1
            && coord.bridgeHostMetrics[secondaryName]?["error"] == nil
            && HostMetricsSnapshot(dict: coord.bridgeHostMetrics[secondaryName] ?? [:]) != nil

        // Two open panes on secondaryName: exiting one with 255 keeps fresh metrics; clean exit 0 on last pane does not mark stale; last pane exiting 255 marks stale
        testApp.ptyWs["0:3"] = "@" + secondaryName
        testApp.ptys["0:3"] = Pty()
        testApp.ptys.removeValue(forKey: "0:3")
        testApp.secondaryPaneDidExit(host: secondaryName, code: 255)
        let stillFreshWithSibling = coord.bridgeHostMetrics[secondaryName]?["stale"] == nil
        testApp.ptys.removeValue(forKey: "0:1")
        testApp.secondaryPaneDidExit(host: secondaryName, code: 0)
        let stillFreshOnCleanExit = coord.bridgeHostMetrics[secondaryName]?["stale"] == nil
        testApp.secondaryPaneDidExit(host: secondaryName, code: 255)
        let markedStaleOnLastDisconnect = (coord.bridgeHostMetrics[secondaryName]?["stale"] as? Bool) == true
        testApp.ptys["0:1"] = Pty()  // restore open pane for dispatch test below
        check("secondaryMetrics: pane start clears error+cooldown for immediate first-output probe, and exit-255 marks stale only on last pane",
              errAfterFail && errClearedBeforeOutput && clearedAndProbed
              && stillFreshWithSibling && stillFreshOnCleanExit && markedStaleOnLastDisconnect)

        // TerminalBridge .probeMetrics dispatch: rejects closed, local, and primary hosts; forces probe for active secondary host inside minInterval
        let web = WKWebView()
        let win = NSWindow(); win.isReleasedWhenClosed = false; win.contentView = web; testApp.termWins[0] = win
        let callsBeforeDispatch = exec.hosts.count
        testApp.termMessage(["cmd": "probeMetrics", "host": "never-opened"], from: web)
        testApp.termMessage(["cmd": "probeMetrics", "host": "local"], from: web)
        testApp.termMessage(["cmd": "probeMetrics", "host": primaryKey], from: web)
        let rejectedUnopened = exec.hosts.count == callsBeforeDispatch
        testClock = Date(timeIntervalSince1970: 8004)  // still inside 30s minInterval
        testApp.termMessage(["cmd": "probeMetrics", "host": secondaryName], from: web)
        let acceptedOpen = exec.hosts.count == callsBeforeDispatch + 1 && exec.hosts.last == secondaryName
            && coord.bridgeHostMetrics[secondaryName]?["stale"] == nil
        check("secondaryMetrics: TerminalBridge .probeMetrics authorizes only open secondary hosts and forces probe inside minInterval",
              rejectedUnopened && acceptedOpen)

        // Closing the pane stops further polling for that secondary host
        coord.secondaryMetrics.minInterval = 0
        let callsBeforeClose = exec.hosts.count
        testApp.ptys.removeValue(forKey: "0:1")
        testApp.ptyWs.removeValue(forKey: "0:1")
        coord.askBridgeMetrics()
        check("secondaryMetrics: askBridgeMetrics stops polling secondary host once all its panes close",
              exec.hosts.count == callsBeforeClose)

        // BridgeContract.TerminalCommand decodes valid probeMetrics and rejects invalid hostnames
        let validCmd = TerminalCommand.decode(["cmd": "probeMetrics", "host": "gpu-box.1"])
        let badCmd = TerminalCommand.decode(["cmd": "probeMetrics", "host": "-oProxyCommand=evil"])
        let validOk: Bool = { if case .probeMetrics(let h) = validCmd { return h == "gpu-box.1" }; return false }()
        check("secondaryMetrics: TerminalCommand.probeMetrics validates host tokens", validOk && badCmd == nil)
    }
}
