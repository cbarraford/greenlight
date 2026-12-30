import Foundation

/// Scriptless host resource probe for secondary SSH hosts (`@<host>` other than `local` and primary `GREENLIGHT_HOST`).
/// Runs a single POSIX `/bin/sh` one-liner over SSH (no Python or Greenlight install required) and parses the output
/// into the same JSON dictionary schema as `scripts/host_metrics.py`.
enum SecondaryHostMetrics {
    struct CpuSample: Sendable, Equatable {
        let idle: UInt64
        let total: UInt64
        let ts: TimeInterval
    }

    struct Thresholds: Sendable, Equatable {
        var memWarnPct: Double = 80.0
        var memCritPct: Double = 92.0
        var diskWarnPct: Double = 85.0
        var diskCritPct: Double = 95.0
        var diskWarnFreeGb: Double = 10.0
        var diskCritFreeGb: Double = 3.0
        var cpuWarnPct: Double = 85.0
        var cpuCritPct: Double = 95.0
        var cpuWarnLoadRatio: Double = 1.5
        var cpuCritLoadRatio: Double = 3.0
        var swapWarnPct: Double = 50.0
        var swapCritPct: Double = 80.0
    }

    static let defaultThresholds = Thresholds()
    static let cpuDeltaMaxAge: TimeInterval = 600.0
    private static let gib: Double = 1_073_741_824.0
    private static let mibKb: Double = 1_048_576.0
    private static let swapTotalRe = try! NSRegularExpression(pattern: #"total\s*=\s*([\d.]+)\s*([BKMGT])"#, options: .caseInsensitive)
    private static let swapUsedRe = try! NSRegularExpression(pattern: #"used\s*=\s*([\d.]+)\s*([BKMGT])"#, options: .caseInsensitive)

    /// POSIX `/bin/sh` probe that gathers CPU, RAM, swap, and disk readings on Linux, macOS, and generic POSIX hosts
    /// in one round-trip with no Python or Greenlight scripts required.
    static let probeCommand = """
    LC_ALL=C; export LC_ALL
    os=$(uname -s 2>/dev/null)
    printf 'OS:%s\\n' "$os"
    printf 'CORES:%s\\n' "$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 1)"
    if [ "$os" = Linux ]; then
      printf 'LOAD:%s\\n' "$(head -n 1 /proc/loadavg 2>/dev/null)"
      awk '/^cpu /{print "STAT:" $0; exit}' /proc/stat 2>/dev/null
      awk '/^(MemTotal|MemAvailable|MemFree|Buffers|Cached|SwapTotal|SwapFree):/{print "MEM:" $1 " " $2}' /proc/meminfo 2>/dev/null
    elif [ "$os" = Darwin ]; then
      printf 'LOAD:%s\\n' "$(sysctl -n vm.loadavg 2>/dev/null)"
      printf 'MEMBYTES:%s\\n' "$(sysctl -n hw.memsize 2>/dev/null)"
      printf 'SWAP:%s\\n' "$(sysctl -n vm.swapusage 2>/dev/null)"
      printf 'PRESSURE:%s\\n' "$(sysctl -n kern.memorystatus_vm_pressure_level 2>/dev/null)"
      vm_stat 2>/dev/null | awk '{print "VM:" $0}'
    else
      printf 'UPTIME:%s\\n' "$(uptime 2>/dev/null)"
    fi
    df -Pk "${HOME:-/}" 2>/dev/null | awk 'NR==2{print "DISK:" $0}'
    """

    /// Distinct secondary SSH hosts (excluding `local` and the primary host) that currently have an active terminal pane.
    static func openSecondaryHosts(
        ptyWs: [String: String],
        activePaneIds: Set<String>,
        primaryHost: String
    ) -> [String] {
        var seen = Set<String>(), out = [String]()
        for (id, ws) in ptyWs where activePaneIds.contains(id) {
            guard let target = paneWhere(ws), !isLocalHost(target.host), !sameHost(target.host, primaryHost) else { continue }
            if seen.insert(target.host).inserted { out.append(target.host) }
        }
        return out.sorted()
    }

    private struct ExtractedLines {
        var osName = ""
        var cores = 1
        var loadLine = ""
        var uptimeLine = ""
        var statLine = ""
        var memLines = [String]()
        var memBytes: UInt64 = 0
        var swapLine = ""
        var pressureLine = ""
        var vmLines = [String]()
        var diskLine = ""
    }

    private static func extractLines(_ output: String) -> ExtractedLines {
        var fields = ExtractedLines()
        for rawLine in output.split(whereSeparator: \.isNewline) {
            let line = String(rawLine)
            if line.hasPrefix("OS:") {
                fields.osName = String(line.dropFirst(3)).trimmingCharacters(in: .whitespaces)
            } else if line.hasPrefix("CORES:") {
                if let n = Int(String(line.dropFirst(6)).trimmingCharacters(in: .whitespaces)), n > 0 { fields.cores = n }
            } else if line.hasPrefix("LOAD:") {
                fields.loadLine = String(line.dropFirst(5))
            } else if line.hasPrefix("UPTIME:") {
                fields.uptimeLine = String(line.dropFirst(7))
            } else if line.hasPrefix("STAT:") {
                fields.statLine = String(line.dropFirst(5))
            } else if line.hasPrefix("MEM:") {
                fields.memLines.append(String(line.dropFirst(4)))
            } else if line.hasPrefix("MEMBYTES:") {
                fields.memBytes = UInt64(String(line.dropFirst(9)).trimmingCharacters(in: .whitespaces)) ?? 0
            } else if line.hasPrefix("SWAP:") {
                fields.swapLine = String(line.dropFirst(5))
            } else if line.hasPrefix("PRESSURE:") {
                fields.pressureLine = String(line.dropFirst(9))
            } else if line.hasPrefix("VM:") {
                fields.vmLines.append(String(line.dropFirst(3)))
            } else if line.hasPrefix("DISK:") {
                fields.diskLine = String(line.dropFirst(5))
            }
        }
        return fields
    }

    static func parse(
        _ output: String,
        prevCpu: CpuSample? = nil,
        now: TimeInterval = Date().timeIntervalSince1970,
        thresholds: Thresholds = defaultThresholds
    ) -> (metrics: [String: Any], cpuSample: CpuSample?)? {
        let fields = extractLines(output)

        let load1 = parseLoad1(fields.loadLine) ?? parseUptimeLoad1(fields.uptimeLine)
        let cpuSample = parseProcStat(fields.statLine, now: now)
        let cpuPct = cpuPercent(current: cpuSample, prev: prevCpu)

        var cpuDict: [String: Any]?
        if load1 != nil || cpuPct != nil {
            let lvl = classifyCpu(pct: cpuPct, load1: load1, cores: fields.cores, thresholds: thresholds)
            var d: [String: Any] = ["cores": fields.cores, "level": lvl.rawValue]
            if let cpuPct { d["pct"] = cpuPct }
            if let load1 { d["load1"] = load1 }
            cpuDict = d
        }

        var memDict: [String: Any]?
        var swapDict: [String: Any]?
        if fields.osName == "Linux" || !fields.memLines.isEmpty {
            let parsed = parseLinuxMeminfo(fields.memLines, thresholds: thresholds)
            memDict = parsed.mem
            swapDict = parsed.swap
        } else if fields.osName == "Darwin" || fields.memBytes > 0 || !fields.vmLines.isEmpty {
            memDict = parseDarwinMem(vmLines: fields.vmLines, totalBytes: fields.memBytes, thresholds: thresholds)
            swapDict = parseDarwinSwap(fields.swapLine, pressure: fields.pressureLine, thresholds: thresholds)
        }

        let diskDict = parseDiskLine(fields.diskLine, thresholds: thresholds)

        guard cpuDict != nil || memDict != nil || swapDict != nil || diskDict != nil else { return nil }

        var overall: HostMetricsLevel = .ok
        var reasons = [String]()
        let parts: [(String, [String: Any]?)] = [("cpu", cpuDict), ("ram", memDict), ("disk", diskDict), ("swap", swapDict)]
        for (label, comp) in parts {
            guard let comp else { continue }
            let lvl = HostMetricsLevel(raw: comp["level"] as? String)
            if lvl > overall { overall = lvl }
            if lvl == .warn || lvl == .critical { reasons.append(label) }
        }

        var out: [String: Any] = ["level": overall.rawValue, "reasons": reasons, "ts": Int(now)]
        if let cpuDict { out["cpu"] = cpuDict }
        if let memDict { out["mem"] = memDict }
        if let swapDict { out["swap"] = swapDict }
        if let diskDict { out["disk"] = diskDict }
        return (out, cpuSample)
    }

    private static func round1(_ v: Double) -> Double { (v * 10.0).rounded() / 10.0 }
    private static func round2(_ v: Double) -> Double { (v * 100.0).rounded() / 100.0 }

    private static func parseLoad1(_ raw: String) -> Double? {
        let cleaned = raw.replacingOccurrences(of: "{", with: " ")
            .replacingOccurrences(of: "}", with: " ")
            .replacingOccurrences(of: ",", with: " ")
        guard let first = cleaned.split(whereSeparator: \.isWhitespace).first,
              let val = Double(first), val.isFinite, val >= 0 else { return nil }
        let rounded = round2(val)
        guard rounded.isFinite else { return nil }
        return rounded
    }

    private static func parseUptimeLoad1(_ raw: String) -> Double? {
        guard let r = raw.range(of: "load average", options: .caseInsensitive) else { return nil }
        let after = raw[r.upperBound...]
        guard let colon = after.firstIndex(of: ":") else { return nil }
        return parseLoad1(String(after[after.index(after: colon)...]))
    }

    private static func parseProcStat(_ raw: String, now: TimeInterval) -> CpuSample? {
        let toks = raw.split(whereSeparator: \.isWhitespace)
        guard toks.count >= 5, toks[0] == "cpu" else { return nil }
        var vals = [UInt64]()
        vals.reserveCapacity(toks.count - 1)
        for tok in toks.dropFirst() {
            guard let v = UInt64(tok) else { return nil }
            vals.append(v)
        }
        let idle = vals[3] &+ (vals.count > 4 ? vals[4] : 0)
        let total = vals.reduce(UInt64(0), &+)
        return CpuSample(idle: idle, total: total, ts: now)
    }

    private static func cpuPercent(current: CpuSample?, prev: CpuSample?) -> Double? {
        guard let cur = current, let prev else { return nil }
        let dt = cur.ts - prev.ts
        guard dt > 0, dt <= cpuDeltaMaxAge, cur.total > prev.total, cur.idle >= prev.idle else { return nil }
        let dTotal = cur.total - prev.total
        let dIdle = cur.idle - prev.idle
        let busy = min(1.0, max(0.0, 1.0 - (Double(dIdle) / Double(dTotal))))
        return round1(busy * 100.0)
    }

    private static func parseLinuxMeminfo(_ lines: [String], thresholds: Thresholds) -> (mem: [String: Any]?, swap: [String: Any]?) {
        var vals = [String: UInt64]()
        for line in lines {
            guard let colon = line.firstIndex(of: ":") else { continue }
            let key = line[..<colon].trimmingCharacters(in: .whitespaces)
            let rest = line[line.index(after: colon)...].split(whereSeparator: \.isWhitespace)
            if let first = rest.first, let num = UInt64(first) { vals[key] = num }
        }
        var mem: [String: Any]?
        if let totalKb = vals["MemTotal"], totalKb > 0 {
            let availKb = vals["MemAvailable"] ?? ((vals["MemFree"] ?? 0) &+ (vals["Buffers"] ?? 0) &+ (vals["Cached"] ?? 0))
            let usedKb = totalKb > availKb ? totalKb - availKb : 0
            let pct = round1(Double(usedKb) * 100.0 / Double(totalKb))
            mem = [
                "used_gb": round1(Double(usedKb) / mibKb),
                "total_gb": round1(Double(totalKb) / mibKb),
                "pct": pct,
                "level": classifyMem(pct: pct, thresholds: thresholds).rawValue,
            ]
        }
        var swap: [String: Any]?
        if let totalKb = vals["SwapTotal"] {
            if totalKb > 0 {
                let freeKb = min(totalKb, vals["SwapFree"] ?? totalKb)
                let usedKb = totalKb - freeKb
                let totalGb = round1(Double(totalKb) / mibKb)
                let pct = round1(Double(usedKb) * 100.0 / Double(totalKb))
                swap = [
                    "used_gb": round1(Double(usedKb) / mibKb),
                    "total_gb": totalGb,
                    "pct": pct,
                    "level": classifySwap(pct: pct, totalGb: totalGb, thresholds: thresholds).rawValue,
                ]
            } else {
                swap = ["used_gb": 0.0, "total_gb": 0.0, "pct": 0.0, "level": HostMetricsLevel.ok.rawValue]
            }
        }
        return (mem, swap)
    }

    private static func parseDarwinMem(vmLines: [String], totalBytes: UInt64, thresholds: Thresholds) -> [String: Any]? {
        guard totalBytes > 0, !vmLines.isEmpty else { return nil }
        var pageSize: UInt64 = 4096
        var pages = [String: UInt64]()
        for line in vmLines {
            if let r = line.range(of: #"page size of\s+(\d+)\s+bytes"#, options: .regularExpression) {
                let numStr = line[r].split(whereSeparator: \.isWhitespace).first { UInt64($0) != nil }
                if let numStr, let sz = UInt64(numStr), sz > 0 { pageSize = sz }
            }
            guard let colon = line.firstIndex(of: ":") else { continue }
            let key = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
            let val = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces).trimmingCharacters(in: CharacterSet(charactersIn: "."))
            if let n = UInt64(val) { pages[key] = n }
        }
        guard !pages.isEmpty else { return nil }
        let usedPages = (pages["pages active"] ?? 0) &+ (pages["pages wired down"] ?? 0) &+ (pages["pages occupied by compressor"] ?? 0)
        let usedBytes = min(totalBytes, usedPages.multipliedReportingOverflow(by: pageSize).overflow ? totalBytes : usedPages * pageSize)
        let pct = round1(Double(usedBytes) * 100.0 / Double(totalBytes))
        return [
            "used_gb": round1(Double(usedBytes) / gib),
            "total_gb": round1(Double(totalBytes) / gib),
            "pct": pct,
            "level": classifyMem(pct: pct, thresholds: thresholds).rawValue,
        ]
    }

    private static func parseDarwinSwap(_ raw: String, pressure: String, thresholds: Thresholds) -> [String: Any]? {
        func extractGb(_ re: NSRegularExpression) -> Double? {
            guard let m = re.firstMatch(in: raw, range: NSRange(raw.startIndex..., in: raw)),
                  let numR = Range(m.range(at: 1), in: raw),
                  let unitR = Range(m.range(at: 2), in: raw),
                  let num = Double(raw[numR]), num.isFinite else { return nil }
            let mult: Double
            switch raw[unitR].uppercased() {
            case "B": mult = 1.0 / gib
            case "K": mult = 1024.0 / gib
            case "M": mult = 1.0 / 1024.0
            case "G": mult = 1.0
            case "T": mult = 1024.0
            default: return nil
            }
            let gb = num * mult
            guard gb.isFinite else { return nil }
            return gb
        }
        guard let totalRaw = extractGb(swapTotalRe), let usedRaw = extractGb(swapUsedRe) else { return nil }
        if totalRaw <= 0 {
            return ["used_gb": 0.0, "total_gb": 0.0, "pct": 0.0, "level": HostMetricsLevel.ok.rawValue]
        }
        let clampedUsed = min(totalRaw, max(0.0, usedRaw))
        let totalGb = round1(totalRaw)
        let usedGb = round1(clampedUsed)
        let pct = round1(clampedUsed * 100.0 / totalRaw)
        guard totalGb.isFinite, usedGb.isFinite, pct.isFinite else { return nil }
        let baseLevel = classifySwap(pct: pct, totalGb: totalGb, thresholds: thresholds)
        let level = capMacosSwap(baseLevel, pressure: pressure)
        return ["used_gb": usedGb, "total_gb": totalGb, "pct": pct, "level": level.rawValue]
    }

    private static func parseDiskLine(_ raw: String, thresholds: Thresholds) -> [String: Any]? {
        let toks = raw.split(whereSeparator: \.isWhitespace).map(String.init)
        guard toks.count >= 5 else { return nil }
        // Locate the `<N>%` capacity token preceded by three integer 1024-byte block counts (handles spaces in filesystem or mount point).
        for i in 3 ..< toks.count where toks[i].hasSuffix("%") && toks[i].dropLast().allSatisfy(\.isNumber) && toks[i].count > 1 {
            guard let totalKb = UInt64(toks[i - 3]), UInt64(toks[i - 2]) != nil, let availKb = UInt64(toks[i - 1]),
                  totalKb > 0 else { continue }
            let freeKb = min(totalKb, availKb)
            let totalGb = round1(Double(totalKb) / mibKb)
            let freeGb = round1(Double(freeKb) / mibKb)
            let pct = round1(Double(totalKb - freeKb) * 100.0 / Double(totalKb))
            return [
                "free_gb": freeGb,
                "total_gb": totalGb,
                "pct": pct,
                "level": classifyDisk(pct: pct, freeGb: freeGb, thresholds: thresholds).rawValue,
            ]
        }
        return nil
    }

    private static func classifyCpu(pct: Double?, load1: Double?, cores: Int, thresholds: Thresholds) -> HostMetricsLevel {
        var lvl: HostMetricsLevel = .ok
        if let pct {
            if pct >= thresholds.cpuCritPct { lvl = max(lvl, .critical) }
            else if pct >= thresholds.cpuWarnPct { lvl = max(lvl, .warn) }
        }
        if let load1, cores > 0 {
            let ratio = load1 / Double(cores)
            if ratio >= thresholds.cpuCritLoadRatio { lvl = max(lvl, .critical) }
            else if ratio >= thresholds.cpuWarnLoadRatio { lvl = max(lvl, .warn) }
        }
        return lvl
    }

    private static func classifyMem(pct: Double, thresholds: Thresholds) -> HostMetricsLevel {
        if pct >= thresholds.memCritPct { return .critical }
        if pct >= thresholds.memWarnPct { return .warn }
        return .ok
    }

    private static func classifySwap(pct: Double, totalGb: Double, thresholds: Thresholds) -> HostMetricsLevel {
        guard totalGb > 0 else { return .ok }
        if pct >= thresholds.swapCritPct { return .critical }
        if pct >= thresholds.swapWarnPct { return .warn }
        return .ok
    }

    private static func capMacosSwap(_ level: HostMetricsLevel, pressure: String) -> HostMetricsLevel {
        switch pressure.trimmingCharacters(in: .whitespacesAndNewlines) {
        case "1": return min(level, .ok)
        case "2": return min(level, .warn)
        default: return level
        }
    }

    private static func classifyDisk(pct: Double, freeGb: Double, thresholds: Thresholds) -> HostMetricsLevel {
        if pct >= thresholds.diskCritPct || freeGb < thresholds.diskCritFreeGb { return .critical }
        if pct >= thresholds.diskWarnPct || freeGb < thresholds.diskWarnFreeGb { return .warn }
        return .ok
    }
}

/// Main-thread poller that runs `SecondaryHostMetrics.probeCommand` over `RemoteExecutor` (`sshRpcMux`) for secondary
/// SSH hosts that have open terminal panes, tracking per-host Linux CPU deltas, deduplicating in-flight probes,
/// tracking mux-fallback replacement processes, discarding superseded callbacks, and capping hung SSH probes.
final class SecondaryHostMetricsPoller {
    var executor: RemoteExecutor = defaultExecutor
    var minInterval: TimeInterval = 5
    var probeTimeout: TimeInterval = 15
    var now: () -> Date = Date.init
    var onMetrics: ((String, [String: Any]) -> Void)?
    var onProbeError: ((String) -> Void)?

    private var inFlight = [String: (proc: Process, startedAt: Date, gen: UInt64)]()
    private var probeGen = [String: UInt64]()
    private var lastProbedAt = [String: Date]()
    private var prevCpu = [String: SecondaryHostMetrics.CpuSample]()

    func probe(host targetHost: String, force: Bool = false) {
        guard !isLocalHost(targetHost) else { return }
        let ts = now()
        if let active = inFlight[targetHost] {
            if ts.timeIntervalSince(active.startedAt) < probeTimeout { return }
            probeGen[targetHost] = (probeGen[targetHost] ?? 0) &+ 1
            terminateProcessGroup(active.proc)
            inFlight[targetHost] = nil
        }
        if !force, let last = lastProbedAt[targetHost], ts.timeIntervalSince(last) < minInterval { return }
        lastProbedAt[targetHost] = ts

        let gen = (probeGen[targetHost] ?? 0) &+ 1
        probeGen[targetHost] = gen

        final class ProbeBox {
            var finished = false
            var lines = [String]()
            var replacedProc: Process?
        }
        let box = ProbeBox()
        let proc = executor.stream(
            SecondaryHostMetrics.probeCommand,
            on: targetHost,
            stdin: "",
            mux: true,
            keepStdin: false,
            onReplace: { [weak self] replacement in
                guard let self, self.probeGen[targetHost] == gen else {
                    terminateProcessGroup(replacement)
                    return
                }
                box.lines.removeAll()
                box.replacedProc = replacement
                if let active = self.inFlight[targetHost], active.gen == gen {
                    self.inFlight[targetHost] = (proc: replacement, startedAt: active.startedAt, gen: gen)
                }
            },
            onLine: { [weak self] line in
                guard let self, self.probeGen[targetHost] == gen else { return }
                box.lines.append(line)
            },
            onFinish: { [weak self] result in
                box.finished = true
                guard let self, self.probeGen[targetHost] == gen else { return }
                if self.inFlight[targetHost]?.gen == gen {
                    self.inFlight[targetHost] = nil
                }
                guard result.succeeded else {
                    self.onProbeError?(targetHost)
                    return
                }
                let output = box.lines.isEmpty ? result.stdout : box.lines.joined(separator: "\n")
                let sampleNow = self.now().timeIntervalSince1970
                guard let parsed = SecondaryHostMetrics.parse(output, prevCpu: self.prevCpu[targetHost], now: sampleNow) else {
                    self.onProbeError?(targetHost)
                    return
                }
                if let sample = parsed.cpuSample { self.prevCpu[targetHost] = sample }
                self.onMetrics?(targetHost, parsed.metrics)
            }
        )
        if !box.finished && probeGen[targetHost] == gen {
            inFlight[targetHost] = (proc: box.replacedProc ?? proc, startedAt: ts, gen: gen)
        }
    }

    func probeAll(_ hosts: [String], force: Bool = false) {
        for h in hosts { probe(host: h, force: force) }
    }

    func clearCooldown(host targetHost: String) {
        lastProbedAt.removeValue(forKey: targetHost)
    }

    func terminateHungProbes() {
        let ts = now()
        var timedOut = [String]()
        for (h, active) in inFlight where ts.timeIntervalSince(active.startedAt) > probeTimeout {
            probeGen[h] = (probeGen[h] ?? 0) &+ 1
            terminateProcessGroup(active.proc)
            inFlight[h] = nil
            timedOut.append(h)
        }
        for h in timedOut { onProbeError?(h) }
    }

    func stopAll() {
        for (h, active) in inFlight {
            probeGen[h] = (probeGen[h] ?? 0) &+ 1
            terminateProcessGroup(active.proc)
        }
        inFlight.removeAll()
    }
}
