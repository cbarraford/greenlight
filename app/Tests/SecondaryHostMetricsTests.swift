import Foundation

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

    // 6. SecondaryHostMetricsPoller: in-flight dedup, minInterval, CPU delta across polls, hung probe replacement, failure handling
    do {
        final class ScriptedExec: RemoteExecutor {
            var calls = [(host: String, cmd: String)]()
            var pending = [(host: String, finish: (RPCResult) -> Void)]()
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                calls.append((h, remote))
                pending.append((h, onFinish))
                return Process()
            }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                Process()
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
        poller.onMetrics = { h, m in delivered.append((h, m)) }

        poller.probe(host: "gpu")
        poller.probe(host: "gpu")  // deduplicated while in-flight
        check("secondaryMetrics: poller deduplicates concurrent in-flight probes for same host", exec.calls.count == 1 && exec.calls[0].host == "gpu")

        let out1 = "OS:Linux\nCORES:4\nLOAD:1.00 0.90 0.80\nSTAT:cpu 200 0 100 700 0\nMEM:MemTotal: 8388608\nMEM:MemAvailable: 4194304\n"
        exec.pending.removeFirst().finish(RPCResult(stdout: out1, stderrTail: "", exitCode: 0))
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
        exec.pending.removeFirst().finish(RPCResult(stdout: out2, stderrTail: "", exitCode: 0))
        let snap2 = delivered.last.flatMap { HostMetricsSnapshot(dict: $0.1) }
        check("secondaryMetrics: poller computes Linux CPU delta % across sequential polls",
              exec.calls.count == 2 && delivered.count == 2 && snap2?.cpu?.pct == 40.0)

        // Hung probe past probeTimeout is replaced; failed exit does not deliver bogus metrics
        clock = Date(timeIntervalSince1970: 5030)
        poller.probe(host: "gpu")
        let hungFinish = exec.pending.removeFirst().finish
        clock = Date(timeIntervalSince1970: 5050)  // +20s > 15s probeTimeout
        poller.probe(host: "gpu")
        let freshFinish = exec.pending.removeFirst().finish
        freshFinish(RPCResult(stdout: "", stderrTail: "ssh timeout", exitCode: 255))
        hungFinish(RPCResult(stdout: out1, stderrTail: "", exitCode: 0))
        check("secondaryMetrics: hung probe replaced after timeout and failed exit is ignored",
              exec.calls.count == 4 && delivered.count == 3)
    }

    // 7. DashboardStreamCoordinator.askBridgeMetrics() probes open secondary hosts and propagates to Core & lastTreesObj
    do {
        final class SyncExec: RemoteExecutor {
            var hosts = [String]()
            let stdout: String
            init(stdout: String) { self.stdout = stdout }
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                hosts.append(h)
                onFinish(RPCResult(stdout: stdout, stderrTail: "", exitCode: 0))
                return Process()
            }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                Process()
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

        coord.askBridgeMetrics()
        let stored = coord.bridgeHostMetrics[secondaryName].flatMap { HostMetricsSnapshot(dict: $0) }
        let treesHm = (coord.lastTreesObj?["hostMetrics"] as? [String: [String: Any]])?[secondaryName]
        let coreSnap = testApp.greenlight.hostMetrics[secondaryName]
        check("secondaryMetrics: askBridgeMetrics probes open secondary host and propagates to bridgeHostMetrics, lastTreesObj, and Core",
              exec.hosts == [secondaryName] && stored?.level == .warn && stored?.reasons == ["ram"]
              && treesHm != nil && coreSnap?.mem?.totalGb == 16.0 && coreSnap?.disk?.freeGb == 100.0)

        // Closing the pane stops further polling for that secondary host
        testApp.ptys.removeValue(forKey: "0:1")
        testApp.ptyWs.removeValue(forKey: "0:1")
        coord.askBridgeMetrics()
        check("secondaryMetrics: askBridgeMetrics stops polling secondary host once all its panes close",
              exec.hosts == [secondaryName])
    }
}
