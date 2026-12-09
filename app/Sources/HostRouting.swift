import AppKit
import Foundation

/// Per-repository host configuration (`host=server|mac|auto`, default `server`) and its resolved target.
struct RepoHostInfo: Equatable {
    let mode: String       // "server" | "mac" | "auto"
    let target: String     // "server" | "mac"
    let needsMac: Bool
    let reason: String
}

func isLocalHost(_ h: String) -> Bool { h.isEmpty || h == "local" }
func hostNorm(_ h: String) -> String { isLocalHost(h) ? "local" : h }
func sameHost(_ a: String, _ b: String) -> Bool { hostNorm(a) == hostNorm(b) }
func hostDisplayName(_ h: String) -> String { isLocalHost(h) ? "this Mac" : h }
func hostBadgeName(_ h: String, defaultHost: String = host) -> String {
    isLocalHost(h) ? (isLocalHost(defaultHost) ? (h.isEmpty ? "local" : h) : "Mac") : h
}

/// Home and code paths for a target host. Tests stay hermetic on greenlightHome/greenlightCode; a remote server's
/// absolute Linux checkout path isn't used on this Mac when a project runs locally.
func hostPaths(for targetHost: String, defaultHost: String = host, home: String = greenlightHome, code: String = greenlightCode) -> (home: String, code: String) {
    if uitest || unittest || !isLocalHost(targetHost) || isLocalHost(defaultHost) { return (home, code) }
    let localHome = ud.string(forKey: "localGreenlightHome") ?? "~/.greenlight"
    let configured = ud.string(forKey: "localGreenlightCode") ?? ""
    if !configured.isEmpty { return (localHome, configured) }
    if FileManager.default.fileExists(atPath: (code as NSString).expandingTildeInPath + "/scripts/chat.py") { return (localHome, code) }
    return (localHome, localSkill)  // the server's path isn't on this Mac: the skill's home, which localBackendPrefix fills
}

/// Where greenlight's scripts live on this Mac when the server holds the main checkout.
let localSkill = "~/.claude/skills/greenlight"
/// Exit code of a Mac-side command whose scripts couldn't be copied from the server (Core.lost explains it).
let localBackendMissing: Int32 = 97

/// A shell prefix for a command on this Mac while the default host is a server: when the skill isn't on this Mac yet (a project
/// that needs the Mac runs its Chief and agents here, #169), copy it from the server's checkout first, once. Without it
/// `python3 …/chat.py` exits 2 and the chat reads "Lost the connection to this Mac (exit 2)". Several commands can start
/// together: one takes the lock and copies, the rest wait for it. "" when there is nothing to do.
func localBackendPrefix(server: String = host, serverCode: String = greenlightCode) -> String {
    guard !isLocalHost(server), !uitest, !unittest, !selftest, hostPaths(for: "local", defaultHost: server, code: serverCode).code == localSkill,
          !FileManager.default.fileExists(atPath: (localSkill as NSString).expandingTildeInPath + "/scripts/chat.py") else { return "" }
    let pack = "tar -C \(shellPath(serverCode)) -czf - --exclude=.git --exclude=app --exclude=memory --exclude=.venv --exclude=node_modules --exclude=__pycache__ ."
    let ssh = (["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + devSsh(server) + ["--", server, pack]).map(shellQuote).joined(separator: " ")
    return """
    gl_d="$HOME/.claude/skills/greenlight"; if [ ! -f "$gl_d/scripts/chat.py" ]; then \
    mkdir -p "$HOME/.claude/skills"; find "$gl_d.installing" -maxdepth 0 -mmin +5 -exec rmdir {} \\; 2>/dev/null; \
    if mkdir "$gl_d.installing" 2>/dev/null; then \
    gl_t=$(mktemp -d "$gl_d.XXXXXX") && \(ssh) | tar -xzf - -C "$gl_t" && [ -f "$gl_t/scripts/chat.py" ] && \
    { rmdir "$gl_d" 2>/dev/null; [ -e "$gl_d" ] || mv "$gl_t" "$gl_d"; }; rm -rf "$gl_t"; rmdir "$gl_d.installing"; \
    else gl_n=0; while [ -d "$gl_d.installing" ] && [ $gl_n -lt 120 ]; do sleep 1; gl_n=$((gl_n+1)); done; fi; \
    [ -f "$gl_d/scripts/chat.py" ] || { printf '%s%s\\n' \(shellQuote("greenlight: couldn't copy greenlight from \(server) to ")) "$gl_d" >&2; exit \(localBackendMissing); }; fi;\u{20}
    """
}

func pyCmd(on targetHost: String = host) -> String {
    let p = hostPaths(for: targetHost)
    return "GREENLIGHT_HOME=\(shellPath(p.home)) GREENLIGHT_TMUX_SOCKET=\(shellQuote(tmuxSocketName)) python3 \(shellPath(p.code))/scripts"
}

func chatCmdFor(session: Int, on targetHost: String = host) -> String {
    let p = hostPaths(for: targetHost), base = "\(pyCmd(on: targetHost))/chat.py"
    if session > 0 { return "CHAT_DIR=\(shellPath(p.home))/chat-\(session) \(base)" }
    return (selftest ? "CHAT_DIR=\(shellPath(p.home))/chat-test " : "") + base
}

func parseRepoHosts(_ raw: Any?) -> [String: RepoHostInfo] {
    guard let dict = raw as? [String: [String: Any]] else { return [:] }
    var out = [String: RepoHostInfo]()
    for (k, v) in dict {
        let m = (v["mode"] as? String ?? "server").lowercased()
        let mode = ["server", "mac", "auto"].contains(m) ? m : "server"
        let needs = v["needs_mac"] as? Bool ?? false
        let t = (v["target"] as? String ?? "").lowercased()
        let target = ["server", "mac"].contains(t) ? t : (mode == "mac" || (mode == "auto" && needs) ? "mac" : "server")
        out[k] = RepoHostInfo(mode: mode, target: target, needsMac: needs, reason: v["reason"] as? String ?? "")
    }
    return out
}

func lookupRepoHost(_ repo: String, in map: [String: RepoHostInfo]) -> RepoHostInfo? {
    if let info = map[repo] { return info }
    let base = String(repo.split(separator: "/").last ?? "")
    return base.isEmpty ? nil : map[base]
}

func resolveRepoTargetHost(_ repo: String, repoHosts: [String: RepoHostInfo], defaultHost: String = host) -> String {
    if isLocalHost(defaultHost) { return "local" }
    return lookupRepoHost(repo, in: repoHosts)?.target == "mac" ? "local" : defaultHost
}

private func combineHostInfo(_ existing: RepoHostInfo?, _ incoming: RepoHostInfo) -> RepoHostInfo {
    let needs = (existing?.needsMac ?? false) || incoming.needsMac
    let reason = !incoming.reason.isEmpty ? incoming.reason : (existing?.reason ?? "")
    let target = (incoming.mode == "mac" || (incoming.mode == "auto" && needs)) ? "mac" : "server"
    return RepoHostInfo(mode: incoming.mode, target: target, needsMac: needs, reason: reason)
}

/// Deterministically merges `incoming` repo host info into `base`: preserves local `needsMac` detection, applies short
/// names first, then qualified `org/repo` entries without letting a default `"server"` entry clobber an explicit mode.
func mergeRepoHostMaps(_ base: [String: RepoHostInfo], _ incoming: [String: RepoHostInfo]) -> [String: RepoHostInfo] {
    var out = base
    let shorts = incoming.keys.filter { !$0.contains("/") }.sorted()
    let qualified = incoming.keys.filter { $0.contains("/") }.sorted()
    for k in shorts {
        guard let v = incoming[k] else { continue }
        out[k] = combineHostInfo(out[k], v)
    }
    for k in qualified {
        guard let v = incoming[k] else { continue }
        let merged = combineHostInfo(out[k], v)
        out[k] = merged
        let b = String(k.split(separator: "/").last ?? "")
        if !b.isEmpty {
            if let cur = out[b] {
                if cur.mode == "server" && merged.mode != "server" {
                    out[b] = combineHostInfo(cur, merged)
                } else if merged.needsMac && !cur.needsMac {
                    let target = (cur.mode == "mac" || cur.mode == "auto") ? "mac" : "server"
                    out[b] = RepoHostInfo(mode: cur.mode, target: target, needsMac: true, reason: !cur.reason.isEmpty ? cur.reason : merged.reason)
                }
            } else {
                out[b] = merged
            }
        }
    }
    return out
}

/// Applies an explicit user host edit for `repo` (including downgrades back to `"server"`), updating `repo`, its bare
/// alias, and any matching qualified `org/<base>` entries so stale entries can't pin the old host.
func setRepoHostInMap(_ base: [String: RepoHostInfo], repo: String, info: RepoHostInfo) -> [String: RepoHostInfo] {
    var out = base
    let b = String(repo.split(separator: "/").last ?? "")
    out[repo] = combineHostInfo(out[repo], info)
    if !b.isEmpty {
        out[b] = combineHostInfo(out[b], info)
        for k in out.keys where k.hasSuffix("/" + b) {
            out[k] = combineHostInfo(out[k], info)
        }
    }
    return out
}

/// Resolves which host Chief runs on for a project selection (`only`: nil = All projects -> server default).
/// A project targets the Mac when any of its repos (from `projList` or `savedProjects`) targets "mac";
/// when every selected project targets the Mac, Chief runs locally.
func resolveProjectHost(only: [String]?, projList: [[String: Any]], savedProjects: [[String: Any]] = [], repoHosts: [String: RepoHostInfo], defaultHost: String = host) -> String {
    if isLocalHost(defaultHost) { return "local" }
    guard let only, !only.isEmpty else { return defaultHost }
    let selected: [[String]] = only.compactMap { id in
        let liveRepos = (projList.first { $0["id"] as? String == id }?["repos"] as? [String]) ?? []
        let savedRepos = (savedProjects.first { $0["id"] as? String == id }?["repos"] as? [String]) ?? []
        let union = Array(Set(liveRepos + savedRepos))
        if !union.isEmpty { return union }
        return projList.contains { $0["id"] as? String == id } || savedProjects.contains { $0["id"] as? String == id } ? [] : nil
    }
    guard !selected.isEmpty else { return defaultHost }
    let allMac = selected.allSatisfy { rs in
        !rs.isEmpty && rs.contains { lookupRepoHost($0, in: repoHosts)?.target == "mac" }
    }
    return allMac ? "local" : defaultHost
}

func switchProjectNote(project: String, host h: String) -> String {
    let whereText = hostDisplayName(h)
    return project.isEmpty ? "Switched to \(whereText). New conversation." : "Switched to \(project) on \(whereText). New conversation."
}

/// Merges dashboard snapshots from server and local Mac hosts, preferring each host's native worktrees so paired
/// Orca runtimes never let one host hijack the other's `_runHost` or overwrite its scan data.
func mergeSnapshots(_ primary: [String: Any]?, _ secondary: [String: Any]?, primaryHost: String, secondaryHost: String) -> [String: Any]? {
    guard primary != nil || secondary != nil else { return nil }
    let tag: ([[String: Any]], String) -> [[String: Any]] = { items, h in items.map { var m = $0; m["_runHost"] = h; return m } }
    let isNative: ([String: Any]) -> Bool = { $0["nativeHost"] as? Bool != false }
    func dedupe(_ a: [[String: Any]], _ b: [[String: Any]]) -> [[String: Any]] {
        let ordered = a.filter(isNative) + b.filter(isNative) + a.filter { !isNative($0) } + b.filter { !isNative($0) }
        var seen = Set<String>(), out = [[String: Any]]()
        for item in ordered {
            let k = (item["path"] as? String) ?? (item["name"] as? String) ?? UUID().uuidString
            if seen.insert(k).inserted { out.append(item) }
        }
        return out
    }
    let pucks = dedupe(tag(primary?["pucks"] as? [[String: Any]] ?? [], primaryHost),
                       tag(secondary?["pucks"] as? [[String: Any]] ?? [], secondaryHost))
    let puckPaths = Set(pucks.compactMap { $0["path"] as? String })
    let trees = dedupe(tag(primary?["trees"] as? [[String: Any]] ?? [], primaryHost),
                       tag(secondary?["trees"] as? [[String: Any]] ?? [], secondaryHost))
        .filter { ($0["path"] as? String).map { !puckPaths.contains($0) } ?? true }
    var out: [String: Any] = ["ts": max(primary?["ts"] as? Int ?? 0, secondary?["ts"] as? Int ?? 0),
                              "scanned": max(primary?["scanned"] as? Int ?? 0, secondary?["scanned"] as? Int ?? 0),
                              "pucks": pucks, "trees": trees]
    let pErr = primary?["scan_error"] as? [String: Any], sErr = secondary?["scan_error"] as? [String: Any]
    if let pErr, let sErr {
        out["scan_error"] = (sErr["ts"] as? Int ?? 0) > (pErr["ts"] as? Int ?? 0) ? sErr : pErr
    } else if let err = pErr ?? sErr {
        out["scan_error"] = err
    }
    out["usage"] = usageOf(primary, secondary)
    if let fs = primary?["full_send"] ?? secondary?["full_send"] { out["full_send"] = fs }  // the Full send chip: greenlight's host's model
    if let hm = hostMetricsOf(primary, secondary, primaryHost: primaryHost, secondaryHost: secondaryHost) {
        out["hostMetrics"] = hm
    }
    // each host's own times: the max above would hide a frozen half under "Live", and another host's scan must not settle this one's hexes
    out["halves"] = [(primary, primaryHost), (secondary, secondaryHost)].compactMap { s, h -> [String: Any]? in
        guard let s else { return nil }
        var m: [String: Any] = ["host": h, "label": hostBadgeName(h, defaultHost: primaryHost), "ts": s["ts"] as? Int ?? 0, "scanned": s["scanned"] as? Int ?? 0]
        m["scan_started"] = s["scan_started"] as? Int  // greenlight.py writes an int; null (an older dash.py) leaves it out
        return m
    }
    return out
}

/// The footer's plan meters (dash.py `usage`) from a merged pair, one per agent: greenlight's host's reading of an agent wins
/// unless it failed while the Mac has a healthy (or windowed) reading; agents only the Mac reports are added after them. nil when neither host sent any.
func usageOf(_ primary: [String: Any]?, _ secondary: [String: Any]?) -> [[String: Any]]? {
    let p = (primary?["usage"] as? [Any])?.compactMap { $0 as? [String: Any] }
    let s = (secondary?["usage"] as? [Any])?.compactMap { $0 as? [String: Any] }
    guard p != nil || s != nil else { return nil }
    let hasWin: ([String: Any]) -> Bool = { !(($0["windows"] as? [Any])?.isEmpty ?? true) }
    let better: ([String: Any], [String: Any]) -> Bool = { a, b in
        let sa = a["state"] as? String, sb = b["state"] as? String
        return (sa == "failed" && sb == "ok") || (sa == "failed" && sb == "failed" && !hasWin(a) && hasWin(b))
    }
    var sById = [String: [String: Any]]()
    for item in s ?? [] { if let id = item["id"] as? String, sById[id] == nil { sById[id] = item } }
    var seen = Set<String>(), out = [[String: Any]]()
    for item in p ?? [] {
        guard let id = item["id"] as? String, seen.insert(id).inserted else { continue }
        out.append(sById[id].map { better(item, $0) ? $0 : item } ?? item)
    }
    for item in s ?? [] {
        guard let id = item["id"] as? String, seen.insert(id).inserted else { continue }
        out.append(item)
    }
    return out
}

/// Merges `dash.py trees` payloads from server and local Mac, deduplicating by path (native host wins) and combining `repoHosts`.
func mergeTreesPayload(_ primary: [String: Any]?, _ secondary: [String: Any]?, primaryHost: String, secondaryHost: String) -> [String: Any]? {
    guard primary != nil || secondary != nil else { return nil }
    let tag: ([[String: Any]], String) -> [[String: Any]] = { items, h in items.map { var m = $0; m["_runHost"] = h; return m } }
    let isNative: ([String: Any]) -> Bool = { $0["nativeHost"] as? Bool != false }
    let pTrees = tag(primary?["trees"] as? [[String: Any]] ?? [], primaryHost)
    let sTrees = tag(secondary?["trees"] as? [[String: Any]] ?? [], secondaryHost)
    let ordered = pTrees.filter(isNative) + sTrees.filter(isNative) + pTrees.filter { !isNative($0) } + sTrees.filter { !isNative($0) }
    var seen = Set<String>(), merged = [[String: Any]]()
    for t in ordered {
        let k = (t["path"] as? String) ?? UUID().uuidString
        if seen.insert(k).inserted { merged.append(t) }
    }
    var hosts = (primary?["repoHosts"] as? [String: [String: Any]]) ?? [:]
    for (k, v) in (secondary?["repoHosts"] as? [String: [String: Any]]) ?? [:] {
        if let ex = hosts[k] {
            let mode = ex["mode"] as? String ?? v["mode"] as? String ?? "server"
            let needs = (ex["needs_mac"] as? Bool ?? false) || (v["needs_mac"] as? Bool ?? false)
            let reason = !(ex["reason"] as? String ?? "").isEmpty ? (ex["reason"] as? String ?? "") : (v["reason"] as? String ?? "")
            let target = (mode == "mac" || (mode == "auto" && needs)) ? "mac" : "server"
            hosts[k] = ["mode": mode, "target": target, "needs_mac": needs, "reason": reason]
        } else {
            hosts[k] = v
        }
    }
    var panes = (primary?["panes"] as? [String: Any]) ?? [:]
    for (k, v) in (secondary?["panes"] as? [String: Any]) ?? [:] { panes[k] = v }
    let pEvents = (primary?["pane_events"] as? [[String: Any]] ?? []) + (secondary?["pane_events"] as? [[String: Any]] ?? [])
    var out: [String: Any] = ["trees": merged, "panes": panes, "repoHosts": hosts]
    if !pEvents.isEmpty { out["pane_events"] = pEvents }
    out["usage"] = usageOf(primary, secondary)
    if let hm = hostMetricsOf(primary, secondary, primaryHost: primaryHost, secondaryHost: secondaryHost) {
        out["hostMetrics"] = hm
    }
    let scan = primary?["scanned"] != nil ? primary : secondary  // the Basement footer's scan facts, all from one host: greenlight's, else the Mac's
    for k in ["ts", "scanned", "scan_error"] { out[k] = scan?[k] }
    // whether each host's listing was complete (dash.py trees: tmux and every ADE answered): unknown on either is unknown, as a
    // pane's worktree and session may be on either;
    // no server trees at all (a merge always has the Mac's) knows nothing of its sessions either
    out["listOk"] = primary != nil && primary?["listOk"] as? Bool != false && secondary?["listOk"] as? Bool != false
    return out
}
/// When the sidebar was last fresh: the last trees fetch's start, or the oldest stream frame among the hosts it lists (needsLocal:
/// the Mac's too, when greenlight runs on a server).
func treesFresh(fetch: Date, server: Date, local: Date, needsLocal: Bool) -> Date { max(fetch, needsLocal ? min(server, local) : server) }
/// A `dash.py trees` answer as its payload: nil unless it's one JSON object (the fetch failed).
func parsedTrees(_ out: String) -> [String: Any]? {
    guard out.hasPrefix("{"), let d = out.data(using: .utf8), let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
          JSONSerialization.isValidJSONObject(o) else { return nil }
    return o
}
/// A host's trees payload after its fetch answered `got`: the newer listing of the two (newerTrees: the current one keeps the
/// fetch's splits; frameNewer, a frame landed after the fetch started: an older fetch loses however old, as one held across a
/// sleep or a slow Mac fetch). A failed fetch (nil) marks the current one stale (listOk false), unless frameNewer: that frame is
/// newer than anything the fetch knew.
func afterFetch(_ cur: [String: Any]?, got: [String: Any]?, frameNewer: Bool) -> [String: Any]? {
    if let got { return newerTrees(got, over: cur, unbounded: frameNewer) }
    var c = cur
    if !frameNewer { c?["listOk"] = false }
    return c
}
/// A host's next trees payload: `b`, unless it was listed before the one it would replace (`listedAt`, on that host's clock: a slow
/// frame landing after a newer fetch, whose missing new workspace would close its tab and end its session); then the current
/// one, with `b`'s splits (drained, so nothing else would deliver them).
func newerTrees(_ b: [String: Any], over cur: [String: Any]?, unbounded: Bool = false) -> [String: Any]? {
    // ponytail: by under 60 s, so a host clock stepped back can't freeze the sidebar (a slow frame is seconds old); a per-host
    // sequence number if a step under 60 s ever matters
    guard let t = (b["listedAt"] as? NSNumber)?.doubleValue, let c = (cur?["listedAt"] as? NSNumber)?.doubleValue, t < c, unbounded || c - t < 60 else { return b }
    var o = cur
    if let pe = b["pane_events"] { o?["pane_events"] = pe }
    return o
}
/// The trees payload to publish after one host's `dash.py trees` answered: both hosts' worktrees (merged when greenlight runs on
/// a server), but each host's pane states only once, from the fetch that read them. Each fetch publishes on its own, so without
/// this the other host's states from the last refresh ride along: a stale "working" after a turn's ping, then the fresh "done",
/// pinged the turn again (terminal.html syncPanes). Spent states are dropped from `server`/`local`.
func treesToPublish(server: inout [String: Any]?, local: inout [String: Any]?, merge: Bool, primaryHost: String,
                    serverPending: Bool = false, localPending: Bool = false) -> [String: Any]? {
    var obj = merge && local != nil ? mergeTreesPayload(server, local, primaryHost: primaryHost, secondaryHost: "local") : server ?? local
    let secForMetrics: [String: Any]? = merge ? local : (server == nil ? local : nil)
    if let hm = hostMetricsOf(server, secForMetrics, primaryHost: primaryHost, secondaryHost: "local") {
        obj?["hostMetrics"] = hm
    }
    // a host's first trees still coming: its sessions are unknown (terminal.html waits, and keeps an attached agent's tab)
    if merge && (server == nil && serverPending || local == nil && localPending) { obj?["hostsPending"] = true }
    server?["panes"] = nil; local?["panes"] = nil
    server?["pane_events"] = nil; local?["pane_events"] = nil
    return obj
}

// MARK: host resource metrics

enum HostMetricsLevel: String, Sendable, Equatable, Comparable {
    case ok, warn, critical
    private var rank: Int { self == .critical ? 2 : (self == .warn ? 1 : 0) }
    static func < (lhs: HostMetricsLevel, rhs: HostMetricsLevel) -> Bool { lhs.rank < rhs.rank }
    init(raw: String?) {
        switch raw {
        case "critical": self = .critical
        case "warn": self = .warn
        default: self = .ok
        }
    }
}

struct HostMetricsSnapshot: Sendable, Equatable {
    struct Cpu: Sendable, Equatable {
        let pct: Double?
        let load1: Double?
        let cores: Int
        let level: HostMetricsLevel
    }
    struct Mem: Sendable, Equatable {
        let usedGb: Double
        let totalGb: Double
        let pct: Double
        let level: HostMetricsLevel
    }
    struct Disk: Sendable, Equatable {
        let freeGb: Double
        let totalGb: Double
        let pct: Double
        let level: HostMetricsLevel
    }
    let level: HostMetricsLevel
    let reasons: [String]
    let ts: Int
    let cpu: Cpu?
    let mem: Mem?
    let swap: Mem?
    let disk: Disk?

    init(level: HostMetricsLevel, reasons: [String], ts: Int, cpu: Cpu?, mem: Mem?, swap: Mem?, disk: Disk?) {
        self.level = level; self.reasons = reasons; self.ts = ts
        self.cpu = cpu; self.mem = mem; self.swap = swap; self.disk = disk
    }

    init?(dict: [String: Any]) {
        func dbl(_ v: Any?) -> Double? {
            if v is Bool { return nil }
            if let d = v as? Double { return d }
            if let i = v as? Int { return Double(i) }
            return (v as? NSNumber)?.doubleValue
        }
        func int(_ v: Any?) -> Int? {
            if v is Bool { return nil }
            if let i = v as? Int { return i }
            return (v as? NSNumber)?.intValue
        }
        let cpuObj = (dict["cpu"] as? [String: Any]).flatMap { c -> Cpu? in
            let pct = dbl(c["pct"]), load1 = dbl(c["load1"]), cores = int(c["cores"]) ?? 1
            guard pct != nil || load1 != nil else { return nil }
            return Cpu(pct: pct, load1: load1, cores: max(1, cores), level: HostMetricsLevel(raw: c["level"] as? String))
        }
        func parseMem(_ raw: Any?) -> Mem? {
            guard let m = raw as? [String: Any], let used = dbl(m["used_gb"]), let total = dbl(m["total_gb"]), let pct = dbl(m["pct"]) else { return nil }
            return Mem(usedGb: used, totalGb: total, pct: pct, level: HostMetricsLevel(raw: m["level"] as? String))
        }
        let memObj = parseMem(dict["mem"])
        let swapObj = parseMem(dict["swap"])
        let diskObj = (dict["disk"] as? [String: Any]).flatMap { d -> Disk? in
            guard let free = dbl(d["free_gb"]), let total = dbl(d["total_gb"]), let pct = dbl(d["pct"]) else { return nil }
            return Disk(freeGb: free, totalGb: total, pct: pct, level: HostMetricsLevel(raw: d["level"] as? String))
        }
        let rawLevel = dict["level"] as? String
        guard rawLevel != nil || cpuObj != nil || memObj != nil || swapObj != nil || diskObj != nil else { return nil }
        let compWorst = [cpuObj?.level, memObj?.level, swapObj?.level, diskObj?.level].compactMap { $0 }.max() ?? .ok
        self.level = max(HostMetricsLevel(raw: rawLevel), compWorst)
        self.reasons = (dict["reasons"] as? [String]) ?? []
        self.ts = int(dict["ts"]) ?? 0
        self.cpu = cpuObj
        self.mem = memObj
        self.swap = swapObj
        self.disk = diskObj
    }

    var cpuBarFraction: Double {
        guard let c = cpu else { return 0 }
        if let pct = c.pct { return min(max(pct / 100.0, 0), 1) }
        if let l = c.load1, c.cores > 0 { return min(max(l / Double(c.cores), 0), 1) }
        return 0
    }

    var cpuSummary: String? {
        guard let c = cpu else { return nil }
        var parts = [String]()
        if let pct = c.pct { parts.append("\(Int(pct.rounded()))%") }
        if let l = c.load1 { parts.append(String(format: "load %.2f", l)) }
        parts.append("\(c.cores)c")
        return parts.joined(separator: " · ")
    }

    var memSummary: String? {
        mem.map { String(format: "%.1f / %.1f GB (%d%%)", $0.usedGb, $0.totalGb, Int($0.pct.rounded())) }
    }

    var swapSummary: String? {
        swap.flatMap { $0.totalGb > 0 ? String(format: "%.1f / %.1f GB (%d%%)", $0.usedGb, $0.totalGb, Int($0.pct.rounded())) : nil }
    }

    var diskSummary: String? {
        disk.map { String(format: "%.1f GB free / %.1f GB (%d%%)", $0.freeGb, $0.totalGb, Int($0.pct.rounded())) }
    }

    var reasonSummary: String? {
        guard !reasons.isEmpty else { return nil }
        let names = reasons.map { r -> String in
            switch r.lowercased() {
            case "cpu": return "CPU"
            case "ram", "mem": return "RAM"
            case "disk": return "disk"
            case "swap": return "swap"
            default: return r
            }
        }
        return (level == .critical ? "Critical: " : "High ") + names.joined(separator: ", ")
    }
}

private func isSingleHostMetrics(_ raw: [String: Any]) -> Bool {
    raw["level"] is String || raw["cpu"] != nil || raw["mem"] != nil || raw["disk"] != nil || raw["swap"] != nil
}

/// Normalizes a payload's `"hostMetrics"` (either a single-host dict from `dash.py` or an already host-keyed map)
/// into a host-keyed dictionary `{ "<host>": { ... } }`.
func extractHostMetrics(_ payload: [String: Any]?, host targetHost: String) -> [String: [String: Any]] {
    guard let raw = payload?["hostMetrics"] as? [String: Any] else { return [:] }
    let key = targetHost.isEmpty ? "local" : targetHost
    if isSingleHostMetrics(raw) { return [key: raw] }
    var out = [String: [String: Any]]()
    for (k, v) in raw {
        if let d = v as? [String: Any], !k.isEmpty { out[k] = d }
    }
    return out
}

/// Combines primary and secondary host metrics into one host-keyed map (`{ "<primaryHost>": {...}, "local": {...} }`).
func hostMetricsOf(_ primary: [String: Any]?, _ secondary: [String: Any]?, primaryHost: String, secondaryHost: String) -> [String: [String: Any]]? {
    var out = extractHostMetrics(secondary, host: secondaryHost)
    for (k, v) in extractHostMetrics(primary, host: primaryHost) { out[k] = v }
    return out.isEmpty ? nil : out
}

/// Parses a host-keyed (or single-host) metrics dictionary into typed `HostMetricsSnapshot` entries.
func parseHostMetricsMap(_ raw: Any?, defaultHost: String = host) -> [String: HostMetricsSnapshot] {
    guard let dict = raw as? [String: Any] else { return [:] }
    let normalized = extractHostMetrics(["hostMetrics": dict], host: defaultHost)
    var out = [String: HostMetricsSnapshot]()
    for (k, v) in normalized {
        if let snap = HostMetricsSnapshot(dict: v) { out[k] = snap }
    }
    return out
}

/// Looks up a host's metrics entry, normalizing `""` to `"local"`.
func hostMetricsEntry(in map: [String: HostMetricsSnapshot], for targetHost: String) -> HostMetricsSnapshot? {
    let key = targetHost.isEmpty ? "local" : targetHost
    return map[key]
}
/// Pane states for a terminal page that just loads (`ready` replays the newest trees payload): every host's states from the current
/// refresh, and only while fresh (5 s since the first of them arrived). An older "working" replayed into a reloaded page would flip an idle pane
/// back to work, and the next fetch's "done" would ping its finished turn again. A refresh that starts drops what the last one saved.
struct PaneReplay {
    private(set) var panes = [String: Any](), at = Date.distantPast
    mutating func start() { panes = [:] }
    mutating func add(_ p: Any?, now: Date = Date()) {  // dated by the refresh's first states: the oldest that a replay carries
        guard let p = p as? [String: Any], !p.isEmpty else { return }
        if panes.isEmpty { at = now }
        panes.merge(p) { _, new in new }
    }
    func replay(_ obj: [String: Any]?, now: Date = Date()) -> [String: Any]? {
        guard var o = obj else { return nil }
        o["panes"] = !panes.isEmpty && now.timeIntervalSince(at) <= 5 ? panes : nil
        o["pane_events"] = nil  // never resurrect already-delivered/closed splits on window reload
        return o
    }
    /// Splits drained (`dash.py` reads and clears pane.py's queue) while an open terminal window hadn't loaded to take them: each
    /// window's first `ready` gets every one (a split's target is in one page, the others skip it), inside pane.py's 300 s; a
    /// reload gets none (it had them), and they're dropped once every open window has.
    private var held = [[String: Any]](), readied = Set<Int>()
    mutating func hold(_ events: Any?, open: Set<Int>) {
        guard open.isEmpty || !open.isSubset(of: readied) else { return }  // every open window loaded: it took them live
        held = Array((held + ((events as? [[String: Any]]) ?? [])).suffix(50))
    }
    /// A closed window: its id may come back as a new one; and if it was the last one still loading, nobody's left to hold for
    /// (none open at all: held for the next, as hold does).
    mutating func forget(_ wid: Int, open: Set<Int>) {
        readied.remove(wid)
        if !open.isEmpty && open.isSubset(of: readied) { held = [] }
    }
    mutating func takeHeld(for wid: Int, open: Set<Int>, now: Date = Date()) -> [[String: Any]] {
        guard readied.insert(wid).inserted else { return [] }
        let cutoff = (now.timeIntervalSince1970 - 300) * 1000
        let fresh = held.filter { (($0["ts"] as? NSNumber)?.doubleValue ?? 0) >= cutoff }
        if open.isSubset(of: readied) { held = [] }
        return fresh
    }
}
