import AppKit
import SwiftUI

// MARK: - Unified Cross-Floor Command Palette (⌘J / ⌘⇧P, DESIGN.md §10.15)

/// Search scope tabs shown under the palette input (hidden in `>` actions mode).
enum PaletteScope: String, CaseIterable, Identifiable, Sendable {
    case all, tab, ws, transcript, host, action
    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "All"
        case .tab: return "Terminals"
        case .ws: return "Workspaces"
        case .transcript: return "Transcripts"
        case .host: return "Hosts"
        case .action: return "Actions"
        }
    }

    func matches(_ kind: PaletteKind) -> Bool {
        switch self {
        case .all: return true
        case .tab: return kind == .tab
        case .ws: return kind == .ws || kind == .project
        case .transcript: return kind == .transcript
        case .host: return kind == .host || kind == .port
        case .action: return kind == .action || kind == .setting
        }
    }

    func next(reverse: Bool = false) -> PaletteScope {
        let all = Self.allCases
        let i = all.firstIndex(of: self) ?? 0
        return all[(i + (reverse ? all.count - 1 : 1)) % all.count]
    }
}

enum PaletteKind: String, Sendable {
    case tab, ws, transcript, host, project, port, setting, action

    var kindLabel: String {
        switch self {
        case .tab: return "Terminal"
        case .ws: return "Workspace"
        case .transcript: return "Transcript"
        case .host: return "Host"
        case .project: return "Project"
        case .port: return "Forwarded port"
        case .setting: return "Settings"
        case .action: return "Action"
        }
    }
}

enum PaletteStatusTone: String, Sendable {
    case needs, yourMove, working, crashed, queued, waiting, done, neutral

    var iconName: String {
        switch self {
        case .needs: return "needs-fill"
        case .yourMove: return "your-move"
        case .working: return "working"
        case .crashed: return "crashed-fill"
        case .queued: return "queued"
        case .waiting: return "waiting"
        case .done: return "done-fill"
        case .neutral: return "branch"
        }
    }

    var bgToken: DSColor {
        switch self {
        case .needs: return DS.Palette.statusNeedsBg
        case .yourMove: return DS.Palette.statusYourMoveBg
        case .working: return DS.Palette.statusWorkingBg
        case .crashed: return DS.Palette.statusCrashedBg
        case .queued: return DS.Palette.statusQueuedBg
        case .waiting: return DS.Palette.statusWaitingBg
        case .done: return DS.Palette.statusDoneBg
        case .neutral: return DS.Palette.elementRest
        }
    }

    var fgToken: DSColor {
        switch self {
        case .needs: return DS.Palette.statusNeedsFg
        case .yourMove: return DS.Palette.statusYourMoveFg
        case .working: return DS.Palette.statusWorkingFg
        case .crashed: return DS.Palette.statusCrashedFg
        case .queued: return DS.Palette.statusQueuedFg
        case .waiting: return DS.Palette.statusWaitingFg
        case .done: return DS.Palette.statusDoneFg
        case .neutral: return DS.Palette.fgMuted
        }
    }

    var iconColor: Color {
        switch self {
        case .needs: return StatusInk.needs
        case .yourMove: return StatusInk.yourMove
        case .working: return StatusInk.working
        case .crashed: return StatusInk.crashed
        case .queued: return StatusInk.queued
        case .waiting: return StatusInk.queued
        case .done: return StatusInk.done
        case .neutral: return dim
        }
    }
}

struct PaletteField: Equatable, Sendable {
    let label: String
    let value: String
    let lower: String
    init(label: String, value: String) {
        self.label = label
        self.value = value
        self.lower = value.lowercased()
    }
}

struct PaletteFact: Equatable, Sendable {
    let label: String
    let value: String
    let tone: PaletteStatusTone?
    init(_ label: String, _ value: String, tone: PaletteStatusTone? = nil) {
        self.label = label
        self.value = value
        self.tone = tone
    }
}

struct PaletteMove: Identifiable, Equatable, Sendable {
    let id: String
    let label: String
    let shortcut: String
    let isPrimary: Bool
    let target: PaletteActionTarget
}

enum PaletteActionTarget: Equatable, Sendable {
    case showTab(key: String, split: Bool)
    case openWorkspace(path: String, newSet: Bool, split: Bool)
    case resumeSession(path: String, harness: String, sessionId: String, bin: String?, home: String?, host: String)
    case copyText(text: String, label: String)
    case openCenterPage(name: String)
    case openHost(hostKey: String, newSet: Bool, split: Bool)
    case switchProject(id: String?, name: String)
    case openPort(host: String, port: Int)
    case closePort(host: String, port: Int)
    case openSetting(tab: String)
    case termAction(id: String, arg: String?)
    case appAction(id: String)
    case openURL(url: String)
    case fixCI(wsPath: String, wsName: String, prompt: String)
    case dwim(text: String)
}

struct PaletteTranscriptHit: Equatable, Sendable {
    let harness: String
    let sessionId: String
    let cwd: String
    let workspace: String
    let exists: Bool
    let title: String
    let role: String
    let snippet: String
    let excerpt: String
    let tsMs: Double
    let matchCount: Int
    let score: Double
    let bin: String?
    let home: String?
    let host: String
}

struct PaletteItem: Identifiable, Equatable, Sendable {
    /// The row in words, for VoiceOver.
    var spoken: String { [title, subtitle, statusLabel ?? "", sideNote].filter { !$0.isEmpty }.joined(separator: ", ") }

    let id: String
    let kind: PaletteKind
    let group: String
    let title: String
    let subtitle: String
    let icon: String
    let statusLabel: String?
    let statusTone: PaletteStatusTone?
    let shortcut: String
    let sideNote: String
    let searchFields: [PaletteField]
    let facts: [PaletteFact]
    let previewKind: String
    let previewTitle: String
    let previewText: String
    let previewIsCode: Bool
    let target: PaletteActionTarget
    let resumeTarget: PaletteActionTarget?
    let wsPath: String?
    let mrURL: String?
    let mrRef: String?
    let ciPrompt: String?
    let centerName: String?
    let recency: Double
    /// Pre-lowercased search fields built once at item creation so per-keystroke ranking allocates zero lowercased copies.
    let titleLower: String
    let titleAndSubLower: String
    let searchBlobLower: String

    init(
        id: String,
        kind: PaletteKind,
        group: String,
        title: String,
        subtitle: String,
        icon: String,
        statusLabel: String?,
        statusTone: PaletteStatusTone?,
        shortcut: String,
        sideNote: String,
        searchFields: [PaletteField],
        facts: [PaletteFact],
        previewKind: String,
        previewTitle: String,
        previewText: String,
        previewIsCode: Bool,
        target: PaletteActionTarget,
        resumeTarget: PaletteActionTarget? = nil,
        wsPath: String?,
        mrURL: String?,
        mrRef: String?,
        ciPrompt: String?,
        centerName: String?,
        recency: Double
    ) {
        self.id = id; self.kind = kind; self.group = group; self.title = title; self.subtitle = subtitle
        self.icon = icon; self.statusLabel = statusLabel; self.statusTone = statusTone; self.shortcut = shortcut
        self.sideNote = sideNote; self.searchFields = searchFields; self.facts = facts; self.previewKind = previewKind
        self.previewTitle = previewTitle; self.previewText = previewText; self.previewIsCode = previewIsCode
        self.target = target; self.resumeTarget = resumeTarget; self.wsPath = wsPath; self.mrURL = mrURL; self.mrRef = mrRef
        self.ciPrompt = ciPrompt; self.centerName = centerName; self.recency = recency
        let tl = title.lowercased()
        self.titleLower = tl
        self.titleAndSubLower = subtitle.isEmpty ? tl : (tl + " " + subtitle.lowercased())
        self.searchBlobLower = searchFields.map(\.lower).joined(separator: " ")
    }

    /// Quick moves shown on the Top Hit card and bound to ↵ / ⌘↵ / ⌥↵ / ⌘F / ⌘O.
    func moves() -> [PaletteMove] {
        switch kind {
        case .action, .setting, .project:
            return [PaletteMove(id: "run", label: kind == .project ? "Switch" : "Run", shortcut: "↵", isPrimary: true, target: target)]
        case .port:
            if case let .openPort(h, p) = target {
                return [
                    PaletteMove(id: "open", label: "Open", shortcut: "↵", isPrimary: true, target: target),
                    PaletteMove(id: "close", label: "Close tunnel", shortcut: "⌘↵", isPrimary: false, target: .closePort(host: h, port: p)),
                ]
            }
            return [PaletteMove(id: "open", label: "Open", shortcut: "↵", isPrimary: true, target: target)]
        case .transcript:
            let primaryLabel: String
            switch target {
            case .openWorkspace: primaryLabel = "Jump to workspace"
            case .resumeSession: primaryLabel = "Resume session"
            case .openCenterPage: primaryLabel = "Open in Center"
            case let .copyText(_, label): primaryLabel = "Copy \(label)"
            default: primaryLabel = "Open"
            }
            var out = [PaletteMove(id: "primary", label: primaryLabel, shortcut: "↵", isPrimary: true, target: target)]
            if let res = resumeTarget, res != target {
                out.append(PaletteMove(id: "resume", label: "Resume session", shortcut: "⌘↵", isPrimary: false, target: res))
            }
            if let name = centerName, !name.isEmpty, target != .openCenterPage(name: name) {
                out.append(PaletteMove(id: "center", label: "Open in Center", shortcut: "", isPrimary: false, target: .openCenterPage(name: name)))
            }
            if let url = mrURL, !url.isEmpty {
                out.append(PaletteMove(id: "openMR", label: "Open \(mrRef ?? "MR")", shortcut: "⌘O", isPrimary: false, target: .openURL(url: url)))
            }
            return out
        case .tab, .ws, .host:
            var out = [PaletteMove(id: "jump", label: "Jump", shortcut: "↵", isPrimary: true, target: target)]
            if let ws = wsPath, (kind == .host || !ws.isEmpty) {
                let newSetTarget: PaletteActionTarget = kind == .host
                    ? .openHost(hostKey: ws, newSet: true, split: false)
                    : .openWorkspace(path: ws, newSet: true, split: false)
                out.append(PaletteMove(id: "newSet", label: "New set of tabs", shortcut: "⌘↵", isPrimary: false, target: newSetTarget))
            }
            if let name = centerName, !name.isEmpty, kind == .ws {
                out.append(PaletteMove(id: "center", label: "Open in Center", shortcut: "", isPrimary: false, target: .openCenterPage(name: name)))
            }
            if let prompt = ciPrompt, !prompt.isEmpty, let ws = wsPath, !ws.isEmpty {
                out.append(PaletteMove(id: "fixCI", label: "Fix CI", shortcut: "⌘F", isPrimary: false, target: .fixCI(wsPath: ws, wsName: title, prompt: prompt)))
            }
            if let url = mrURL, !url.isEmpty {
                out.append(PaletteMove(id: "openMR", label: "Open \(mrRef ?? "MR")", shortcut: "⌘O", isPrimary: false, target: .openURL(url: url)))
            }
            return out
        }
    }

    /// Target executed on ⌘↵ (new set of tabs for workspaces/tabs/hosts, resume session for transcripts, close tunnel for ports, else primary).
    var cmdEnterTarget: PaletteActionTarget {
        if kind == .transcript, let res = resumeTarget { return res }
        if kind == .port, case let .openPort(h, p) = target { return .closePort(host: h, port: p) }
        if kind == .host, let ws = wsPath { return .openHost(hostKey: ws, newSet: true, split: false) }
        if (kind == .ws || kind == .tab), let ws = wsPath, !ws.isEmpty { return .openWorkspace(path: ws, newSet: true, split: false) }
        return target
    }

    /// Target executed on ⌥↵ (jump and split right in Basement).
    var optEnterTarget: PaletteActionTarget {
        switch target {
        case let .showTab(key, _): return .showTab(key: key, split: true)
        case let .openWorkspace(path, _, _): return .openWorkspace(path: path, newSet: false, split: true)
        case let .openHost(hostKey, _, _): return .openHost(hostKey: hostKey, newSet: false, split: true)
        default: return target
        }
    }
}

struct PaletteRankedItem: Identifiable, Equatable {
    var id: String { item.id }
    let item: PaletteItem
    let score: Double
    let hitIndices: [Int]
    let viaField: String?
    let isTopHit: Bool
}

// MARK: - Fuzzy Matching & Field Search

struct PaletteFuzzyMatch: Equatable, Sendable {
    let score: Double
    let hits: [Int]
}

/// Subsequence fuzzy matcher matching terminal.html's scoring: contiguous runs (+3) and word starts (+2) win, shorter strings break ties.
/// Fast ASCII UTF-8 byte path avoids Character-array allocations on the 99% ASCII case; falls back to Character arrays for Unicode.
func paletteFuzzy(_ query: String, _ target: String, preLowered: Bool = false) -> PaletteFuzzyMatch? {
    if query.isEmpty { return PaletteFuzzyMatch(score: 0, hits: []) }
    if query.utf8.allSatisfy({ $0 < 0x80 }) && target.utf8.allSatisfy({ $0 < 0x80 }) {
        let qBytes = Array(query.utf8)
        let tBytes = Array(target.utf8)
        let qCount = qBytes.count
        guard tBytes.count >= qCount else { return nil }
        var hits: [Int] = []
        hits.reserveCapacity(qCount)
        var score = 0.0
        var j = 0
        var prev = -2
        var qCh = preLowered ? qBytes[0] : asciiLower(qBytes[0])
        for i in 0..<tBytes.count {
            let c = preLowered ? tBytes[i] : asciiLower(tBytes[i])
            if c == qCh {
                let boundary = i == 0 || isASCIIPaletteBoundary(tBytes[i - 1])
                score += 1.0 + (i == prev + 1 ? 3.0 : 0.0) + (boundary ? 2.0 : 0.0)
                hits.append(i)
                prev = i
                j += 1
                if j == qCount { break }
                qCh = preLowered ? qBytes[j] : asciiLower(qBytes[j])
            }
        }
        guard j == qCount else { return nil }
        return PaletteFuzzyMatch(score: score - Double(tBytes.count) / 100.0, hits: hits)
    }
    let q = Array((preLowered ? query : query.lowercased()))
    if q.isEmpty { return PaletteFuzzyMatch(score: 0, hits: []) }
    let chars = Array((preLowered ? target : target.lowercased()))
    var hits: [Int] = []
    hits.reserveCapacity(q.count)
    var score = 0.0
    var j = 0
    var prev = -2
    for i in chars.indices where j < q.count {
        if chars[i] == q[j] {
            let boundary = i == 0 || isPaletteBoundary(chars[i - 1])
            score += 1.0 + (i == prev + 1 ? 3.0 : 0.0) + (boundary ? 2.0 : 0.0)
            hits.append(i)
            prev = i
            j += 1
        }
    }
    guard j == q.count else { return nil }
    return PaletteFuzzyMatch(score: score - Double(chars.count) / 100.0, hits: hits)
}

@inline(__always) private func asciiLower(_ b: UInt8) -> UInt8 { (b >= 65 && b <= 90) ? (b &+ 32) : b }
@inline(__always) private func isASCIIPaletteBoundary(_ b: UInt8) -> Bool {
    b == 32 || b == 9 || b == 10 || b == 13 || b == 47 || b == 95 || b == 46 || b == 45 || b == 58
}

private func isPaletteBoundary(_ ch: Character) -> Bool {
    ch.isWhitespace || ch == "/" || ch == "_" || ch == "." || ch == "-" || ch == ":"
}

func paletteSnippet(_ text: String, matchStart: Int, matchLen: Int) -> String {
    let chars = Array(text)
    let lo = max(0, matchStart - 12)
    let hi = min(chars.count, matchStart + matchLen + 28)
    let slice = String(chars[lo..<hi]).replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression)
    return (lo > 0 ? "…" : "") + slice
}

// MARK: - Window Project Scope Filter

/// Mirrors WindowGeometry.swift (`buildProjectList`) and terminal.html (`projOf` / `inView` / `homes`)
/// so Jump (⌘J) lists and matches only workspaces, tabs, and workspace commands within the window's
/// selected projects (or everything when all projects are selected).
struct PaletteProjectScope {
    private let selected: Set<String>
    private let namedProjects: [(id: String, repos: Set<String>, paths: Set<String>, dirs: [String])]
    private let repoOwner: [String: String]
    private let allowedHosts: Set<String>?

    init?(selectedProjects: [String]?, savedProjects: [[String: Any]], configuredProjects: [[String: Any]], rawTrees: [[String: Any]]) {
        guard let selectedProjects, !selectedProjects.isEmpty else { return nil }
        let selectedSet = Set(selectedProjects)
        self.selected = selectedSet

        var projs: [(id: String, repos: Set<String>, paths: Set<String>, dirs: [String])] = []
        var idIndex: [String: Int] = [:]
        var nameIndex: [String: Int] = [:]
        func addOrMerge(_ p: [String: Any]) {
            guard let id = p["id"] as? String, !id.isEmpty else { return }
            let repos = (p["repos"] as? [String]) ?? []
            let paths = (p["paths"] as? [String]) ?? []
            let dirs = (p["dirs"] as? [String]) ?? []
            if let idx = idIndex[id] {
                for r in repos { projs[idx].repos.insert(r) }
                for path in paths { projs[idx].paths.insert(path) }
                for d in dirs where !projs[idx].dirs.contains(d) { projs[idx].dirs.append(d) }
            } else {
                let idx = projs.count
                projs.append((id: id, repos: Set(repos), paths: Set(paths), dirs: dirs))
                idIndex[id] = idx
            }
            if let name = p["name"] as? String, !name.isEmpty, nameIndex[name.lowercased()] == nil {
                nameIndex[name.lowercased()] = idIndex[id]
            }
        }
        // Ingest projects.json first so configured repos/dirs survive even when trees has 0 worktrees for a repo.
        for p in configuredProjects { addOrMerge(p) }
        for p in savedProjects { addOrMerge(p) }

        let explicitRepos = Set(projs.flatMap(\.repos))
        for w in rawTrees {
            guard w["main"] as? Bool == true, let repo = w["project"] as? String, !repo.isEmpty,
                  let raw = (w["cfg"] as? [String: Any])?["name"] as? String else { continue }
            let name = String(raw.trimmingCharacters(in: .whitespacesAndNewlines).prefix(80))
            guard !name.isEmpty, name.lowercased() != "no man's land", !explicitRepos.contains(repo) else { continue }
            if let i = nameIndex[name.lowercased()] {
                projs[i].repos.insert(repo)
            } else {
                let slug = name.lowercased().replacingOccurrences(of: #"[^a-z0-9_]+"#, with: "_", options: .regularExpression)
                let id = "p" + String(slug.prefix(40))
                if let i = idIndex[id] {
                    projs[i].repos.insert(repo)
                } else {
                    let idx = projs.count
                    projs.append((id: id, repos: [repo], paths: [], dirs: []))
                    idIndex[id] = idx
                    nameIndex[name.lowercased()] = idx
                }
            }
        }

        var owner: [String: String] = [:]
        for p in projs {
            for r in p.repos where owner[r] == nil { owner[r] = p.id }
        }
        let mains = rawTrees.filter { $0["main"] as? Bool == true }
        for p in projs where !p.dirs.isEmpty {
            for w in mains {
                guard let r = w["project"] as? String, !r.isEmpty, owner[r] == nil,
                      let path = w["path"] as? String, !path.isEmpty else { continue }
                if p.dirs.contains(where: { Self.under(path, $0) }) {
                    owner[r] = p.id
                }
            }
        }

        var hostRestrict: Set<String>? = nil
        if selectedSet.count == 1, let onlyId = selectedSet.first, !onlyId.isEmpty {
            let mainTrees = mains.filter { w in
                Self.ownerId(
                    path: (w["path"] as? String) ?? "",
                    repo: (w["project"] as? String) ?? "",
                    repoOwner: owner,
                    namedProjects: projs
                ) == onlyId
            }
            if let cfg = mainTrees.lazy.compactMap({ $0["cfg"] as? [String: Any] }).first,
               let cfgHosts = cfg["hosts"] as? [String] {
                hostRestrict = Set(cfgHosts)
            }
        }

        self.namedProjects = projs
        self.repoOwner = owner
        self.allowedHosts = hostRestrict
    }

    private static func under(_ path: String, _ dir: String) -> Bool {
        if dir.hasSuffix("/") { return path.hasPrefix(dir) }
        return path == dir || path.hasPrefix(dir + "/")
    }

    private static func ownerId(
        path: String,
        repo: String,
        repoOwner: [String: String],
        namedProjects: [(id: String, repos: Set<String>, paths: Set<String>, dirs: [String])]
    ) -> String {
        if !repo.isEmpty, let id = repoOwner[repo] { return id }
        if !path.isEmpty {
            for p in namedProjects where p.paths.contains(path) { return p.id }
            for p in namedProjects where p.dirs.contains(where: { under(path, $0) }) { return p.id }
        }
        return ""
    }

    /// Owning project id (`""` for No Man's Land) for a workspace or tab.
    private func ownerId(path: String, repo: String) -> String {
        Self.ownerId(path: path, repo: repo, repoOwner: repoOwner, namedProjects: namedProjects)
    }

    func includesWorkspace(path: String, repo: String) -> Bool {
        selected.contains(ownerId(path: path, repo: repo))
    }

    func includesTab(ws: String, repo: String) -> Bool {
        if ws.isEmpty || ws.hasPrefix("@") { return true }
        return includesWorkspace(path: ws, repo: repo)
    }

    func includesHost(_ hostName: String, hasOpenTabs: Bool) -> Bool {
        guard let allowedHosts else { return true }
        return isLocalHost(hostName) || allowedHosts.contains(hostName) || hasOpenTabs
    }
}

// MARK: - Pure Item Builder (Cross-Floor Data Assembly)

enum PaletteBuilder {
    static let groupOrder = ["needs", "tab", "ws", "transcript", "project", "host", "port", "setting", "This tab", "Commands", "Basement", "Center", "Go to"]

    private static func nonEmpty(_ value: String?) -> String? {
        value.flatMap { $0.isEmpty ? nil : $0 }
    }

    private static func indexTrees(_ trees: [[String: Any]]) -> (
        byPath: [String: [String: Any]],
        byName: [String: [String: Any]],
        uniqueByName: [String: [String: Any]]
    ) {
        var byPath: [String: [String: Any]] = [:]
        var byName: [String: [String: Any]] = [:]
        var nameCounts: [String: Int] = [:]
        for t in trees {
            if let p = t["path"] as? String, !p.isEmpty { byPath[p] = t }
            if let n = t["name"] as? String, !n.isEmpty {
                byName[n] = t
                nameCounts[n, default: 0] += 1
            }
        }
        let uniqueByName = byName.filter { nameCounts[$0.key] == 1 }
        return (byPath, byName, uniqueByName)
    }

    private static func indexPucks(_ pucks: [[String: Any]]) -> [String: [String: Any]] {
        var byPath: [String: [String: Any]] = [:]
        for p in pucks {
            if let path = p["path"] as? String, !path.isEmpty { byPath[path] = p }
        }
        return byPath
    }

    private static func repoOf(
        ws: String,
        fallbackRepo: String?,
        puckByPath: [String: [String: Any]],
        treeByPath: [String: [String: Any]]
    ) -> String {
        nonEmpty(puckByPath[ws]?["repo"] as? String)
            ?? nonEmpty(treeByPath[ws]?["project"] as? String)
            ?? nonEmpty(fallbackRepo)
            ?? ""
    }

    static func groupTitle(_ group: String) -> String {
        switch group {
        case "needs": return "Needs you"
        case "tab": return "Recent terminals"
        case "ws": return "Workspaces"
        case "transcript": return "Transcripts"
        case "project": return "Projects"
        case "host": return "Hosts"
        case "port": return "Forwarded ports"
        case "setting": return "Settings"
        default: return group
        }
    }

    /// scoped: hits outside the window's projects are dropped here afterwards, so ask for the script's most (its MAX_LIMIT).
    /// ponytail: a project whose hits all rank past 100 still shows none; pass the projects to the script if that happens.
    static func transcriptCommand(query: String, scoped: Bool, on h: String) -> String {
        "\(pyCmd(on: h))/transcript_search.py \(query.isEmpty ? "recent" : "search --stdin") --limit \(scoped ? 100 : 25) --budget 0.4 --sync-ttl 5"
    }

    static func parseTranscriptHits(_ obj: [String: Any], host: String) -> (hits: [PaletteTranscriptHit], pending: Int) {
        let pending = (obj["pending"] as? Int) ?? 0
        guard let rawHits = obj["hits"] as? [[String: Any]] else { return ([], pending) }
        let hits: [PaletteTranscriptHit] = rawHits.compactMap { h in
            guard let harness = h["harness"] as? String, !harness.isEmpty else { return nil }
            let sid = (h["session_id"] as? String) ?? ""
            let cwd = (h["cwd"] as? String) ?? ""
            let ws = (h["workspace"] as? String) ?? (cwd.isEmpty ? "" : (cwd as NSString).lastPathComponent)
            let exists = (h["exists"] as? Bool) ?? false
            let title = (h["title"] as? String) ?? ""
            let role = (h["role"] as? String) ?? "assistant"
            let snippet = (h["snippet"] as? String) ?? ""
            let excerpt = (h["excerpt"] as? String) ?? snippet
            let tsMs = (h["ts_ms"] as? Double) ?? Double((h["ts_ms"] as? Int) ?? 0)
            let matchCount = (h["match_count"] as? Int) ?? 0
            let score = (h["score"] as? Double) ?? Double((h["score"] as? Int) ?? 0)
            let bin = nonEmpty(h["bin"] as? String)
            let home = nonEmpty(h["home"] as? String)
            return PaletteTranscriptHit(
                harness: harness, sessionId: sid, cwd: cwd, workspace: ws, exists: exists,
                title: title, role: role, snippet: snippet, excerpt: excerpt,
                tsMs: tsMs, matchCount: matchCount, score: score, bin: bin, home: home, host: host
            )
        }
        return (hits, pending)
    }

    private static func transcriptHarnessMeta(_ harness: String) -> (label: String, icon: String) {
        switch harness {
        case "claude": return ("Claude", "claude")
        case "codex": return ("Codex", "openai")
        case "agy": return ("Antigravity", "agy")
        case "gemini": return ("Gemini", "agy")
        case "opencode": return ("OpenCode", "chat-text")
        case "pi": return ("Pi", "chat-text")
        default: return (harness.capitalized, "chat-text")
        }
    }

    private static func transcriptRelativeAge(_ tsMs: Double, now: Date) -> String {
        guard tsMs > 0 else { return "" }
        let secs = max(0, now.timeIntervalSince1970 - tsMs / 1000.0)
        if secs < 60 { return "just now" }
        if secs < 3600 { return "\(Int(secs / 60))m ago" }
        if secs < 86400 { return "\(Int(secs / 3600))h ago" }
        if secs < 14 * 86400 { return "\(Int(secs / 86400))d ago" }
        return Date(timeIntervalSince1970: tsMs / 1000.0).formatted(.dateTime.month(.abbreviated).day())
    }

    private static func normHostKey(_ h: String?, fallback: String) -> String {
        let raw = nonEmpty(h) ?? fallback
        return isLocalHost(raw) ? "local" : raw
    }

    static func buildTranscriptItems(
        hits: [PaletteTranscriptHit],
        pucks: [[String: Any]],
        treesObj: [String: Any]?,
        primaryHost: String,
        localHostLabel: String,
        selectedProjects: [String]? = nil,
        savedProjects: [[String: Any]] = [],
        configuredProjects: [[String: Any]] = [],
        now: Date = Date()
    ) -> [PaletteItem] {
        let rawTrees = (treesObj?["trees"] as? [[String: Any]]) ?? []
        let projectScope = PaletteProjectScope(
            selectedProjects: selectedProjects,
            savedProjects: savedProjects,
            configuredProjects: configuredProjects,
            rawTrees: rawTrees
        )

        var puckByHostPath: [String: [String: Any]] = [:]
        for p in pucks where p["nativeHost"] as? Bool != false {
            if let path = p["path"] as? String, !path.isEmpty {
                let hk = normHostKey(p["_runHost"] as? String, fallback: primaryHost)
                puckByHostPath["\(hk)|\(path)"] = p
            }
        }
        var treeByHostPath: [String: [String: Any]] = [:]
        for t in rawTrees where t["nativeHost"] as? Bool != false {
            if let path = t["path"] as? String, !path.isEmpty {
                let hk = normHostKey(t["_runHost"] as? String, fallback: primaryHost)
                treeByHostPath["\(hk)|\(path)"] = t
            }
        }

        var seenIds = Set<String>()
        var seenEmpty = Set<String>()
        var out: [PaletteItem] = []
        for hit in hits {
            let hitHost = normHostKey(hit.host, fallback: primaryHost)
            let hostPathKey = "\(hitHost)|\(hit.cwd)"
            let puck = !hit.cwd.isEmpty ? puckByHostPath[hostPathKey] : nil
            let tree = !hit.cwd.isEmpty ? treeByHostPath[hostPathKey] : nil
            let repo = nonEmpty(puck?["repo"] as? String) ?? nonEmpty(tree?["project"] as? String) ?? ""
            if let scope = projectScope {
                if hit.cwd.isEmpty || !scope.includesWorkspace(path: hit.cwd, repo: repo) { continue }
            }

            let itemId: String
            if !hit.sessionId.isEmpty {
                itemId = "tr:\(hitHost):\(hit.harness):\(hit.sessionId)"
                if !seenIds.insert(itemId).inserted { continue }
            } else {
                let emptyKey = "\(hitHost):\(hit.harness):\(hit.cwd):\(Int(hit.tsMs)):\(hit.snippet.prefix(40))"
                if !seenEmpty.insert(emptyKey).inserted { continue }
                itemId = "tr:\(hitHost):\(hit.harness):anon#\(out.count)"
            }

            let meta = transcriptHarnessMeta(hit.harness)
            let wsDisplay = nonEmpty(puck?["name"] as? String)
                ?? nonEmpty(tree?["name"] as? String)
                ?? nonEmpty(hit.workspace)
                ?? nonEmpty(hit.title)
                ?? (hit.sessionId.isEmpty ? meta.label : String(hit.sessionId.prefix(12)))
            let rolePrefix: String
            switch hit.role {
            case "user": rolePrefix = "You"
            case "tool": rolePrefix = "Tool"
            default: rolePrefix = meta.label
            }
            let rawSub = hit.snippet.isEmpty ? hit.title : "\(rolePrefix): \(hit.snippet)"
            let age = transcriptRelativeAge(hit.tsMs, now: now)
            let sideNote: String
            if hit.matchCount > 1 && !age.isEmpty {
                sideNote = "\(hit.matchCount) hits · \(age)"
            } else if hit.matchCount > 1 {
                sideNote = "\(hit.matchCount) hits"
            } else {
                sideNote = age
            }

            let mr = (puck?["mr"] as? [String: Any]) ?? (tree?["mr"] as? [String: Any])
            let mrRef = nonEmpty(mr?["ref"] as? String)
            let mrURL = nonEmpty(mr?["web_url"] as? String)
            let branch = nonEmpty(puck?["branch"] as? String) ?? nonEmpty(tree?["branch"] as? String) ?? ""
            let centerName = nonEmpty(puck?["name"] as? String)
            let hostShown = isLocalHost(hit.host) ? localHostLabel : hit.host

            let canResume = hit.exists && !hit.cwd.isEmpty && !hit.sessionId.isEmpty
            let resumeTarget: PaletteActionTarget? = canResume
                ? .resumeSession(path: hit.cwd, harness: hit.harness, sessionId: hit.sessionId, bin: hit.bin, home: hit.home, host: hit.host)
                : nil
            let isKnownWs = puck != nil || tree != nil
            let primaryTarget: PaletteActionTarget
            if isKnownWs && hit.exists && !hit.cwd.isEmpty {
                primaryTarget = .openWorkspace(path: hit.cwd, newSet: false, split: false)
            } else if let res = resumeTarget {
                primaryTarget = res
            } else if let cname = centerName {
                primaryTarget = .openCenterPage(name: cname)
            } else {
                let copyVal = !hit.sessionId.isEmpty ? hit.sessionId : (hit.snippet.isEmpty ? wsDisplay : hit.snippet)
                primaryTarget = .copyText(text: copyVal, label: hit.sessionId.isEmpty ? "snippet" : "session ID")
            }

            var facts: [PaletteFact] = []
            if !wsDisplay.isEmpty {
                facts.append(PaletteFact("Workspace", hit.exists || hit.cwd.isEmpty ? wsDisplay : "\(wsDisplay) (removed)"))
            }
            facts.append(PaletteFact("Harness", meta.label))
            if !hit.sessionId.isEmpty {
                facts.append(PaletteFact("Session", String(hit.sessionId.prefix(16))))
            }
            if !hit.title.isEmpty && hit.title != wsDisplay {
                facts.append(PaletteFact("Title", hit.title))
            }
            facts.append(PaletteFact("Speaker", rolePrefix))
            if !age.isEmpty { facts.append(PaletteFact("When", age)) }
            if !branch.isEmpty { facts.append(PaletteFact("Branch", branch)) }
            if let mrRef { facts.append(PaletteFact(mrWord(mrRef), mrRef)) }
            facts.append(PaletteFact("Host", hostShown))
            if hit.matchCount > 1 {
                facts.append(PaletteFact("Matches", "\(hit.matchCount) in session"))
            }

            out.append(PaletteItem(
                id: itemId,
                kind: .transcript,
                group: "transcript",
                title: wsDisplay,
                subtitle: rawSub,
                icon: meta.icon,
                statusLabel: nil,
                statusTone: nil,
                shortcut: "",
                sideNote: sideNote,
                searchFields: [],
                facts: facts,
                previewKind: "Transcript · \(meta.label)",
                previewTitle: hit.matchCount > 0 ? "Matched snippet" : "Latest message",
                previewText: hit.excerpt.isEmpty ? hit.snippet : hit.excerpt,
                previewIsCode: hit.role == "tool",
                target: primaryTarget,
                resumeTarget: resumeTarget,
                wsPath: hit.cwd.isEmpty ? nil : hit.cwd,
                mrURL: mrURL,
                mrRef: mrRef,
                ciPrompt: nil,
                centerName: centerName,
                recency: hit.score > 0 ? hit.score : (hit.tsMs / 1_000_000_000.0)
            ))
        }
        return out
    }

    static func buildItems(
        pucks: [[String: Any]],
        treesObj: [String: Any]?,
        termSnap: [String: Any]?,
        sshHosts: [String],
        primaryHost: String,
        localHostLabel: String,
        savedProjects: [[String: Any]],
        forwardedPorts: [String],
        currentFloor: String,
        settingsMac: [(String, String, String)],
        settingsGl: [(String, String, String)],
        liveHostMetrics: [String: HostMetricsSnapshot] = [:],
        selectedProjects: [String]? = nil,
        configuredProjects: [[String: Any]] = []
    ) -> [PaletteItem] {
        var out: [PaletteItem] = []

        let rawTrees = (treesObj?["trees"] as? [[String: Any]]) ?? []
        let projectScope = PaletteProjectScope(
            selectedProjects: selectedProjects,
            savedProjects: savedProjects,
            configuredProjects: configuredProjects,
            rawTrees: rawTrees
        )

        // Index full trees & pucks first so project classification can inherit repo metadata before filtering.
        let allTrees = indexTrees(rawTrees)
        let allPuckByPath = indexPucks(pucks)

        let visiblePucks: [[String: Any]] = projectScope.map { scope in
            pucks.filter { p in
                let path = p["path"] as? String ?? ""
                let name = p["name"] as? String ?? ""
                let matchedTree = !path.isEmpty ? allTrees.byPath[path] : (!name.isEmpty ? allTrees.uniqueByName[name] : nil)
                let effectivePath = !path.isEmpty ? path : ((matchedTree?["path"] as? String) ?? "")
                let repo = nonEmpty(p["repo"] as? String) ?? nonEmpty(matchedTree?["project"] as? String) ?? ""
                return scope.includesWorkspace(path: effectivePath, repo: repo)
            }
        } ?? pucks

        let visibleTrees: [[String: Any]] = projectScope.map { scope in
            rawTrees.filter { t in
                scope.includesWorkspace(path: t["path"] as? String ?? "", repo: (t["project"] as? String) ?? "")
            }
        } ?? rawTrees

        // Index visible trees & pucks so out-of-scope workspaces cannot shadow or merge onto in-scope ones.
        let visTrees = indexTrees(visibleTrees)
        let treeByPath = visTrees.byPath
        let treeByName = visTrees.byName
        let puckByPath = indexPucks(visiblePucks)

        // Filter open tabs by the window's project selection and index by workspace path.
        let rawTabs = (termSnap?["tabs"] as? [[String: Any]]) ?? []
        let visibleTabs: [[String: Any]] = projectScope.map { scope in
            rawTabs.filter { t in
                let ws = t["ws"] as? String ?? ""
                let repo = repoOf(ws: ws, fallbackRepo: t["repo"] as? String, puckByPath: allPuckByPath, treeByPath: allTrees.byPath)
                return scope.includesTab(ws: ws, repo: repo)
            }
        } ?? rawTabs
        var tabsByWs: [String: [[String: Any]]] = [:]
        for t in visibleTabs {
            let ws = t["ws"] as? String ?? ""
            tabsByWs[ws, default: []].append(t)
        }

        // 1. Workspaces & MRs (merge visible pucks + any non-dir visible trees not already in pucks)
        var seenWsPaths = Set<String>()
        var seenWsNames = Set<String>()
        var wsRecords: [(puck: [String: Any]?, tree: [String: Any]?)] = []
        for p in visiblePucks {
            let path = p["path"] as? String ?? ""
            let name = p["name"] as? String ?? ""
            if !path.isEmpty { seenWsPaths.insert(path) }
            if path.isEmpty && !name.isEmpty { seenWsNames.insert(name) }  // two repositories can each have a "main": the name only stands in for a missing path
            wsRecords.append((p, !path.isEmpty ? treeByPath[path] : treeByName[name]))
        }
        for t in visibleTrees {
            let path = t["path"] as? String ?? ""
            let name = t["name"] as? String ?? ""
            if (!path.isEmpty && seenWsPaths.contains(path)) || (!name.isEmpty && seenWsNames.contains(name)) { continue }
            wsRecords.append((nil, t))
        }

        for rec in wsRecords {
            if let item = buildWorkspaceItem(puck: rec.puck, tree: rec.tree, primaryHost: primaryHost, localHostLabel: localHostLabel, tabsByWs: tabsByWs) {
                out.append(item)
            }
        }

        // 2. Basement open tabs (sorted by recency)
        for t in visibleTabs {
            if let item = buildTabItem(t, puckByPath: puckByPath, treeByPath: treeByPath, primaryHost: primaryHost, localHostLabel: localHostLabel) {
                out.append(item)
            }
        }

        // 3. Saved projects
        let projectItems = buildProjectItems(savedProjects: savedProjects)
        out.append(contentsOf: projectItems)

        // 4. Hosts (this Mac + primary host + ~/.ssh/config hosts)
        var mergedMetrics = parseHostMetricsMap(treesObj?["hostMetrics"], defaultHost: primaryHost)
        for (k, v) in liveHostMetrics { mergedMetrics[k] = v }
        out.append(contentsOf: buildHostItems(
            sshHosts: sshHosts,
            primaryHost: primaryHost,
            localHostLabel: localHostLabel,
            rawTrees: visibleTrees,
            rawTabs: visibleTabs,
            hostMetrics: mergedMetrics,
            projectScope: projectScope
        ))

        // 5. Active forwarded ports
        out.append(contentsOf: buildPortItems(forwardedPorts: forwardedPorts, localHostLabel: localHostLabel))

        // 6. Settings panes
        out.append(contentsOf: buildSettingsItems(settingsMac: settingsMac, settingsGl: settingsGl, primaryHost: primaryHost))

        // 7. Cross-floor + Basement + Saved commands actions
        let curWs = (termSnap?["curWs"] as? String) ?? ""
        let curWsRepo = repoOf(
            ws: curWs,
            fallbackRepo: rawTabs.first(where: { ($0["ws"] as? String) == curWs })?["repo"] as? String,
            puckByPath: allPuckByPath,
            treeByPath: allTrees.byPath
        )
        let curWsInScope = projectScope?.includesTab(ws: curWs, repo: curWsRepo) ?? true
        out.append(contentsOf: buildActionItems(
            termSnap: termSnap,
            currentFloor: currentFloor,
            curWsInScope: curWsInScope,
            projectScope: projectScope,
            allPuckByPath: allPuckByPath,
            allTreeByPath: allTrees.byPath
        ))

        return out
    }

    private static func statusOf(state: String?, agent: String?, mr: [String: Any]?) -> (label: String, tone: PaletteStatusTone)? {
        switch state ?? "" {
        case "needs": return ("Needs you", .needs)
        case "raised": return ("Your move", .yourMove)
        case "crashed": return ("Crashed", .crashed)
        case "working": return ("Working", .working)
        case "queued": return ("Queued", .queued)
        case "quiet", "waiting": return ("Waiting", .waiting)
        case "done": return ("Done", .done)
        default:
            if agent == "waiting" { return ("Asking", .needs) }
            if agent == "working" { return ("Working", .working) }
            if let m = mr, m["state"] as? String == "merged" { return ("Merged", .done) }
            return nil
        }
    }

    private static func buildWorkspaceItem(
        puck: [String: Any]?,
        tree: [String: Any]?,
        primaryHost: String,
        localHostLabel: String,
        tabsByWs: [String: [[String: Any]]]
    ) -> PaletteItem? {
        let name = (puck?["name"] as? String) ?? (tree?["name"] as? String) ?? ""
        let path = (puck?["path"] as? String) ?? (tree?["path"] as? String) ?? ""
        guard !name.isEmpty || !path.isEmpty else { return nil }
        let title = name.isEmpty ? (path as NSString).lastPathComponent : name
        let state = (puck?["state"] as? String) ?? (tree?["state"] as? String)
        let agentDict = puck?["agent"] as? [String: Any]
        let agentState = (agentDict?["state"] as? String) ?? (tree?["agent"] as? String)
        let agentType = (agentDict?["type"] as? String) ?? ""
        let mr = (puck?["mr"] as? [String: Any]) ?? (tree?["mr"] as? [String: Any])
        let status = statusOf(state: state, agent: agentState, mr: mr)
        let isNeeds = status?.tone == .needs || status?.tone == .crashed
        let group = isNeeds ? "needs" : "ws"

        let repo = nonEmpty(puck?["repo"] as? String) ?? nonEmpty(tree?["project"] as? String) ?? ""
        let branch = (puck?["branch"] as? String) ?? (tree?["branch"] as? String) ?? ""
        let goal = (puck?["goal"] as? String) ?? (tree?["goal"] as? String) ?? ""
        let why = (puck?["why"] as? String) ?? (tree?["why"] as? String) ?? ""
        let wsHost = (puck?["host"] as? String) ?? (tree?["host"] as? String) ?? primaryHost
        let hostShown = isLocalHost(wsHost) ? localHostLabel : wsHost

        let mrRef = mr?["ref"] as? String
        let mrTitle = mr?["title"] as? String
        let mrURL = mr?["web_url"] as? String
        let mrState = mr?["state"] as? String
        let mrDraft = mr?["draft"] as? Bool ?? false
        let mrPipeline = mr?["pipeline"] as? String
        let mrTarget = mr?["target_branch"] as? String
        let mrMilestone = mr?["milestone"] as? String
        let mrAuthor = (mr?["by"] as? [String: Any])?["name"] as? String
        let mrAssignees = ((mr?["assignees"] as? [[String: Any]]) ?? []).compactMap { $0["name"] as? String }.joined(separator: ", ")
        let mrLabels = ((mr?["labels"] as? [String]) ?? []).joined(separator: ", ")
        let mrDesc = mr?["description"] as? String

        let moves = (puck?["moves"] as? [[String: Any]]) ?? (tree?["moves"] as? [[String: Any]]) ?? []
        let ciMove = moves.first { ($0["kind"] as? String) == "ci" }
        let ciPrompt = ciMove?["prompt"] as? String
        let failingJobs = moves.flatMap { ($0["jobs"] as? [String]) ?? [] }

        let subParts = [repo, branch, mrRef].compactMap { s -> String? in
            guard let s, !s.isEmpty else { return nil }
            return s
        }
        let subtitle = subParts.joined(separator: " · ")

        var fields: [PaletteField] = []
        func addField(_ label: String, _ value: String?) {
            if let value, !value.isEmpty { fields.append(PaletteField(label: label, value: value)) }
        }
        addField(mrWord(mrRef), mrRef)
        addField(mrWord(mrRef), mrTitle)
        addField("Repo", repo)
        addField("Branch", branch)
        addField("Goal", goal)
        addField("Status", why)
        addField("State", status?.label)
        addField("Agent", agentType)
        addField("Host", hostShown)
        addField("Path", path)
        addField("Target", mrTarget)
        addField("Milestone", mrMilestone)
        addField("Author", mrAuthor)
        addField("Assigned", mrAssignees)
        addField("Labels", mrLabels)
        if !failingJobs.isEmpty { addField("Failing", failingJobs.joined(separator: ", ")) }
        addField("Description", mrDesc)

        var facts: [PaletteFact] = []
        if let mrRef, !mrRef.isEmpty {
            let stText = mrDraft ? "draft" : (mrState ?? "")
            facts.append(PaletteFact(mrWord(mrRef), stText.isEmpty ? mrRef : "\(mrRef) · \(stText)"))
        }
        if let mrTitle, !mrTitle.isEmpty { facts.append(PaletteFact("Title", mrTitle)) }
        if let mrPipeline, !mrPipeline.isEmpty, mrState == "opened" {
            let ciTone: PaletteStatusTone = mrPipeline == "failed" ? .crashed : mrPipeline == "running" ? .working : mrPipeline == "success" ? .done : .neutral
            let jobSuffix = failingJobs.isEmpty ? "" : ": " + failingJobs.joined(separator: ", ")
            facts.append(PaletteFact("CI", mrPipeline + jobSuffix, tone: ciTone))
        }
        facts.append(PaletteFact("Host", hostShown))
        let wsOpenTabs = tabsByWs[path] ?? []
        if !wsOpenTabs.isEmpty {
            let sets = Set(wsOpenTabs.compactMap { $0["set"] as? String }).count
            facts.append(PaletteFact("Tabs", "\(max(1, sets)) set\(sets == 1 ? "" : "s") · \(wsOpenTabs.count) tab\(wsOpenTabs.count == 1 ? "" : "s")"))
        }

        let lastLines = wsOpenTabs.compactMap { $0["lastLines"] as? String }.first { !$0.isEmpty } ?? ""
        let previewTitle: String
        let previewText: String
        let previewIsCode: Bool
        if !lastLines.isEmpty {
            previewTitle = agentState == "waiting" ? "Asking you" : "Last lines"
            previewText = lastLines
            previewIsCode = true
        } else if !why.isEmpty {
            previewTitle = "Latest"
            previewText = why
            previewIsCode = false
        } else if !goal.isEmpty {
            previewTitle = "Goal"
            previewText = goal
            previewIsCode = false
        } else {
            previewTitle = ""
            previewText = ""
            previewIsCode = false
        }

        let target: PaletteActionTarget = !path.isEmpty
            ? .openWorkspace(path: path, newSet: false, split: false)
            : .openCenterPage(name: name)

        return PaletteItem(
            id: "ws:\(path.isEmpty ? name : path)",
            kind: .ws,
            group: group,
            title: title,
            subtitle: subtitle,
            icon: status?.tone.iconName ?? "branch",
            statusLabel: status?.label,
            statusTone: status?.tone,
            shortcut: "",
            sideNote: "",
            searchFields: fields,
            facts: facts,
            previewKind: "Workspace",
            previewTitle: previewTitle,
            previewText: previewText,
            previewIsCode: previewIsCode,
            target: target,
            wsPath: path.isEmpty ? nil : path,
            mrURL: mrURL,
            mrRef: mrRef,
            ciPrompt: ciPrompt,
            centerName: name.isEmpty ? nil : name,
            recency: 0
        )
    }

    private static func buildTabItem(
        _ tab: [String: Any],
        puckByPath: [String: [String: Any]],
        treeByPath: [String: [String: Any]],
        primaryHost: String,
        localHostLabel: String
    ) -> PaletteItem? {
        guard let key = tab["key"] as? String, !key.isEmpty else { return nil }
        let name = (tab["name"] as? String) ?? "Session"
        let ws = (tab["ws"] as? String) ?? ""
        let wsLabel = (tab["wsName"] as? String) ?? (ws.isEmpty ? localHostLabel : (ws as NSString).lastPathComponent)
        let bell = tab["bell"] as? Bool ?? false
        let working = tab["working"] as? Bool ?? false
        let agent = tab["agent"] as? String ?? ""
        let shortcut = tab["shortcut"] as? String ?? ""
        let lastLines = tab["lastLines"] as? String ?? ""
        let used = (tab["used"] as? Double) ?? Double((tab["used"] as? Int) ?? 0)
        let paneTitles = (tab["paneTitles"] as? [String]) ?? []
        let cwds = (tab["cwds"] as? [String]) ?? []

        let icon: String
        switch agent {
        case "claude": icon = "claude"
        case "codex": icon = "openai"
        case "agy", "gemini": icon = "agy"
        default: icon = bell ? "bell-fill" : working ? "working" : "terminal"
        }

        let statusLabel: String? = bell ? "Bell" : working ? "Working" : nil
        let statusTone: PaletteStatusTone? = bell ? .needs : working ? .working : nil

        let puck = puckByPath[ws]
        let tree = treeByPath[ws]
        let mr = (puck?["mr"] as? [String: Any]) ?? (tree?["mr"] as? [String: Any])
        let branch = (puck?["branch"] as? String) ?? (tree?["branch"] as? String) ?? ""
        let repo = repoOf(ws: ws, fallbackRepo: tab["repo"] as? String, puckByPath: puckByPath, treeByPath: treeByPath)

        var fields: [PaletteField] = []
        for t in paneTitles where !t.isEmpty { fields.append(PaletteField(label: "Pane", value: t)) }
        for c in cwds where !c.isEmpty { fields.append(PaletteField(label: "Folder", value: c)) }
        if !wsLabel.isEmpty { fields.append(PaletteField(label: "Workspace", value: wsLabel)) }
        if !branch.isEmpty { fields.append(PaletteField(label: "Branch", value: branch)) }
        if !repo.isEmpty { fields.append(PaletteField(label: "Repo", value: repo)) }
        if let mrRef = mr?["ref"] as? String, !mrRef.isEmpty { fields.append(PaletteField(label: mrWord(mrRef), value: mrRef)) }
        if let mrTitle = mr?["title"] as? String, !mrTitle.isEmpty { fields.append(PaletteField(label: mrWord(mr?["ref"] as? String), value: mrTitle)) }

        var facts: [PaletteFact] = [PaletteFact("Workspace", wsLabel)]
        if !repo.isEmpty { facts.append(PaletteFact("Project", repo)) }
        if !branch.isEmpty { facts.append(PaletteFact("Branch", branch)) }
        let wsHost = ws.hasPrefix("@") ? String(ws.dropFirst()) : ((puck?["host"] as? String) ?? primaryHost)
        facts.append(PaletteFact("Host", isLocalHost(wsHost) ? localHostLabel : wsHost))
        if let setIdx = tab["setIndex"] as? Int, let tabIdx = tab["tabIndex"] as? Int, let setCnt = tab["setCount"] as? Int {
            facts.append(PaletteFact("Tabs", "set \(setIdx) · tab \(tabIdx) of \(setCnt)"))
        }

        return PaletteItem(
            id: "tab:\(key)",
            kind: .tab,
            group: "tab",
            title: name,
            subtitle: wsLabel,
            icon: icon,
            statusLabel: statusLabel,
            statusTone: statusTone,
            shortcut: shortcut,
            sideNote: "",
            searchFields: fields,
            facts: facts,
            previewKind: "Terminal",
            previewTitle: lastLines.isEmpty ? "" : "Last lines",
            previewText: lastLines,
            previewIsCode: !lastLines.isEmpty,
            target: .showTab(key: key, split: false),
            wsPath: ws.isEmpty ? nil : ws,
            mrURL: mr?["web_url"] as? String,
            mrRef: mr?["ref"] as? String,
            ciPrompt: nil,
            centerName: puck?["name"] as? String,
            recency: used
        )
    }

    private static func buildProjectItems(savedProjects: [[String: Any]]) -> [PaletteItem] {
        guard !savedProjects.isEmpty else { return [] }
        var out: [PaletteItem] = []
        out.append(PaletteItem(
            id: "proj:__all__",
            kind: .project,
            group: "project",
            title: "All projects",
            subtitle: "Clear project filter",
            icon: "folder",
            statusLabel: nil,
            statusTone: nil,
            shortcut: "",
            sideNote: "",
            searchFields: [PaletteField(label: "Project", value: "all projects clear filter")],
            facts: [PaletteFact("Projects", "\(savedProjects.count) configured")],
            previewKind: "Project",
            previewTitle: "Scope",
            previewText: "Shows every configured project in this window.",
            previewIsCode: false,
            target: .switchProject(id: nil, name: "All projects"),
            wsPath: nil,
            mrURL: nil,
            mrRef: nil,
            ciPrompt: nil,
            centerName: nil,
            recency: 0
        ))
        for proj in savedProjects {
            guard let id = proj["id"] as? String, !id.isEmpty,
                  let name = proj["name"] as? String, !name.isEmpty else { continue }
            let repos = (proj["repos"] as? [String]) ?? []
            let dirs = (proj["dirs"] as? [String]) ?? []
            let countLabel = [
                repos.isEmpty ? nil : "\(repos.count) repo\(repos.count == 1 ? "" : "s")",
                dirs.isEmpty ? nil : "\(dirs.count) folder\(dirs.count == 1 ? "" : "s")",
            ].compactMap { $0 }.joined(separator: " · ")
            var fields: [PaletteField] = []
            if !repos.isEmpty { fields.append(PaletteField(label: "Repos", value: repos.joined(separator: ", "))) }
            if !dirs.isEmpty { fields.append(PaletteField(label: "Folders", value: dirs.joined(separator: ", "))) }
            var facts: [PaletteFact] = []
            if !repos.isEmpty { facts.append(PaletteFact("Repos", repos.joined(separator: ", "))) }
            if !dirs.isEmpty { facts.append(PaletteFact("Folders", dirs.joined(separator: ", "))) }
            out.append(PaletteItem(
                id: "proj:\(id)",
                kind: .project,
                group: "project",
                title: name,
                subtitle: countLabel.isEmpty ? "Saved project" : countLabel,
                icon: "folder",
                statusLabel: nil,
                statusTone: nil,
                shortcut: "",
                sideNote: "",
                searchFields: fields,
                facts: facts,
                previewKind: "Project",
                previewTitle: "Action",
                previewText: "Filters this window to \(name).",
                previewIsCode: false,
                target: .switchProject(id: id, name: name),
                wsPath: nil,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            ))
        }
        return out
    }

    private static func metricTone(_ level: HostMetricsLevel) -> PaletteStatusTone? {
        switch level {
        case .critical: return .crashed
        case .warn: return .needs
        case .ok: return nil
        }
    }

    private static func buildHostItems(
        sshHosts: [String],
        primaryHost: String,
        localHostLabel: String,
        rawTrees: [[String: Any]],
        rawTabs: [[String: Any]],
        hostMetrics: [String: HostMetricsSnapshot],
        projectScope: PaletteProjectScope?
    ) -> [PaletteItem] {
        var names: [String] = ["local"]
        if !isLocalHost(primaryHost), !names.contains(primaryHost) { names.append(primaryHost) }
        for h in sshHosts where !h.isEmpty && !names.contains(h) { names.append(h) }

        return names.compactMap { h in
            let local = isLocalHost(h)
            let isPrimary = local ? isLocalHost(primaryHost) : h == primaryHost
            let canonicalTag = "@\(local ? "local" : h)"
            // terminal.html's HOMES uses "" for the primary GREENLIGHT_HOST and "@<name>" for all other hosts.
            let hostKey = isPrimary ? "" : canonicalTag
            if let projectScope {
                let hasHostTabs = rawTabs.contains {
                    let tw = ($0["ws"] as? String) ?? ""
                    return tw == hostKey || tw == canonicalTag
                }
                if !projectScope.includesHost(h, hasOpenTabs: hasHostTabs) { return nil }
            }
            let title = local ? localHostLabel : h
            let wsCount = rawTrees.filter {
                let th = ($0["host"] as? String) ?? primaryHost
                return local ? isLocalHost(th) : th == h
            }.count
            let tabCount = rawTabs.filter {
                let tw = ($0["ws"] as? String) ?? ""
                return tw == hostKey || tw == canonicalTag || (!tw.hasPrefix("@") && isPrimary)
            }.count

            let m = hostMetricsEntry(in: hostMetrics, for: local ? "local" : h)
            let level = m?.level ?? .ok
            let statusLabel: String? = level == .critical ? "Critical" : level == .warn ? "Warning" : nil
            let statusTone: PaletteStatusTone? = metricTone(level)

            var facts: [PaletteFact] = [
                PaletteFact("Workspaces", "\(wsCount)"),
                PaletteFact("Tabs", "\(tabCount) open"),
            ]
            if let cpu = m?.cpu, let text = m?.cpuSummary {
                facts.append(PaletteFact("CPU", text, tone: metricTone(cpu.level)))
            }
            if let mem = m?.mem, let text = m?.memSummary {
                facts.append(PaletteFact("RAM", text, tone: metricTone(mem.level)))
            }
            if let disk = m?.disk, let text = m?.diskSummary {
                facts.append(PaletteFact("Disk", text, tone: metricTone(disk.level)))
            }
            if let swap = m?.swap, let text = m?.swapSummary {
                facts.append(PaletteFact("Swap", text, tone: metricTone(swap.level)))
            }

            let fields: [PaletteField] = [
                PaletteField(label: "Host", value: local ? "local mac \(localHostLabel)" : "ssh \(h)"),
            ]
            return PaletteItem(
                id: "host:\(canonicalTag)",
                kind: .host,
                group: "host",
                title: title,
                subtitle: local ? "this Mac" : (isPrimary ? "primary ssh host" : "ssh"),
                icon: local ? "laptop" : "host",
                statusLabel: statusLabel,
                statusTone: statusTone,
                shortcut: "",
                sideNote: "",
                searchFields: fields,
                facts: facts,
                previewKind: local ? "Host · this Mac" : "Host · ssh",
                previewTitle: m?.reasonSummary != nil ? "Pressure" : "Here",
                previewText: m?.reasonSummary ?? "↵ opens a shell \(local ? "here" : "on \(h)").\n⌘↵ opens it as its own set.",
                previewIsCode: false,
                target: .openHost(hostKey: hostKey, newSet: false, split: false),
                wsPath: hostKey,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            )
        }
    }

    private static func buildPortItems(forwardedPorts: [String], localHostLabel: String) -> [PaletteItem] {
        forwardedPorts.sorted().compactMap { key in
            let parts = key.split(separator: ":", maxSplits: 1).map(String.init)
            guard parts.count == 2, let port = Int(parts[1]), (1024...65535).contains(port) else { return nil }
            let h = parts[0]
            let hostLabel = isLocalHost(h) ? localHostLabel : h
            return PaletteItem(
                id: "port:\(key)",
                kind: .port,
                group: "port",
                title: "localhost:\(port)",
                subtitle: "Forwarded from \(hostLabel)",
                icon: "external",
                statusLabel: "Open",
                statusTone: .working,
                shortcut: "",
                sideNote: "",
                searchFields: [
                    PaletteField(label: "Port", value: "\(port) localhost:\(port)"),
                    PaletteField(label: "Host", value: hostLabel),
                ],
                facts: [
                    PaletteFact("URL", "http://localhost:\(port)"),
                    PaletteFact("Host", hostLabel),
                ],
                previewKind: "Forwarded port",
                previewTitle: "Tunnel",
                previewText: "↵ opens http://localhost:\(port) in your browser.\n⌘↵ closes the SSH tunnel.",
                previewIsCode: false,
                target: .openPort(host: h, port: port),
                wsPath: nil,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            )
        }
    }

    private static func buildSettingsItems(
        settingsMac: [(String, String, String)],
        settingsGl: [(String, String, String)],
        primaryHost: String
    ) -> [PaletteItem] {
        let hostText = hostDisplayName(primaryHost)
        let macItems = settingsMac.map { pane in
            PaletteItem(
                id: "setting:\(pane.0)",
                kind: .setting,
                group: "setting",
                title: "Settings: \(pane.0)",
                subtitle: "This Mac",
                icon: pane.1,
                statusLabel: nil,
                statusTone: nil,
                shortcut: pane.0 == "General" ? "⌘," : "",
                sideNote: "",
                searchFields: [PaletteField(label: "Setting", value: "\(pane.0) \(pane.2)")],
                facts: [PaletteFact("Section", "This Mac"), PaletteFact("Pane", pane.0)],
                previewKind: "Settings · This Mac",
                previewTitle: "Includes",
                previewText: pane.2,
                previewIsCode: false,
                target: .openSetting(tab: pane.0),
                wsPath: nil,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            )
        }
        let glItems = settingsGl.map { pane in
            PaletteItem(
                id: "setting:\(pane.0)",
                kind: .setting,
                group: "setting",
                title: "Settings: \(pane.0)",
                subtitle: "Greenlight on \(hostText)",
                icon: pane.1,
                statusLabel: nil,
                statusTone: nil,
                shortcut: "",
                sideNote: "",
                searchFields: [PaletteField(label: "Setting", value: "\(pane.0) \(pane.2)")],
                facts: [PaletteFact("Section", "Greenlight on \(hostText)"), PaletteFact("Pane", pane.0)],
                previewKind: "Settings · \(hostText)",
                previewTitle: "Includes",
                previewText: pane.2,
                previewIsCode: false,
                target: .openSetting(tab: pane.0),
                wsPath: nil,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            )
        }
        return macItems + glItems
    }

    private static func buildActionItems(
        termSnap: [String: Any]?,
        currentFloor: String,
        curWsInScope: Bool,
        projectScope: PaletteProjectScope?,
        allPuckByPath: [String: [String: Any]],
        allTreeByPath: [String: [String: Any]]
    ) -> [PaletteItem] {
        var out: [PaletteItem] = []

        // Basement tab-local actions reported by term.paletteSnapshot()
        if let rawActs = termSnap?["actions"] as? [[String: Any]] {
            let curWsName = curWsInScope ? "" : ((termSnap?["curWsName"] as? String) ?? "")
            for a in rawActs {
                guard let id = a["id"] as? String, let title = a["title"] as? String else { continue }
                let group = (a["group"] as? String) ?? "Basement"
                // When Jump opens from Center over a Basement sitting on an out-of-scope workspace,
                // omit curWs-bound actions so another project's workspace name never matches or leaks.
                let curWsBound = group == "This tab" || id == "newTab" || id == "newSet"
                if !curWsInScope && currentFloor == "center" && curWsBound {
                    continue
                }
                if let scope = projectScope, let targetWs = a["ws"] as? String {
                    let targetRepo = repoOf(ws: targetWs, fallbackRepo: a["repo"] as? String, puckByPath: allPuckByPath, treeByPath: allTreeByPath)
                    if !scope.includesTab(ws: targetWs, repo: targetRepo) { continue }
                }
                let icon = (a["icon"] as? String) ?? "terminal"
                let shortcut = (a["shortcut"] as? String) ?? ""
                let desc = (a["desc"] as? String) ?? ""
                out.append(PaletteItem(
                    id: "termAct:\(id)",
                    kind: .action,
                    group: group,
                    title: title,
                    subtitle: "",
                    icon: icon,
                    statusLabel: nil,
                    statusTone: nil,
                    shortcut: shortcut,
                    sideNote: "",
                    // On the Basement or Pipe an out-of-scope tab's actions stay usable, but the workspace
                    // name inside a description (Split right, Diff, New tab) must not match.
                    searchFields: [PaletteField(label: "Action", value: "\(title) \(curWsName.isEmpty ? desc : desc.replacingOccurrences(of: curWsName, with: ""))")],
                    facts: shortcut.isEmpty ? [] : [PaletteFact("Shortcut", shortcut)],
                    previewKind: "Action · \(group.lowercased())",
                    previewTitle: desc.isEmpty ? "" : "Description",
                    previewText: desc,
                    previewIsCode: false,
                    target: .termAction(id: id, arg: nil),
                    wsPath: nil,
                    mrURL: nil,
                    mrRef: nil,
                    ciPrompt: nil,
                    centerName: nil,
                    recency: 0
                ))
            }
        }

        // Saved .greenlight.json commands from Basement snapshot (only when its workspace is in this window's projects)
        if curWsInScope, let rawCmds = termSnap?["commands"] as? [[String: Any]] {
            for c in rawCmds {
                guard let id = c["id"] as? String, let name = c["name"] as? String, let run = c["run"] as? String else { continue }
                let isAgent = c["agent"] as? Bool ?? false
                let agentLbl = (c["agentLabel"] as? String) ?? "agent"
                let cfg = (c["cfgFile"] as? String) ?? ".greenlight.json"
                let side = isAgent ? "Paste into \(agentLbl)" : "Run in new tab"
                out.append(PaletteItem(
                    id: "savedCmd:\(id)",
                    kind: .action,
                    group: "Commands",
                    title: name,
                    subtitle: run,
                    icon: isAgent ? "claude" : "terminal",
                    statusLabel: nil,
                    statusTone: nil,
                    shortcut: "",
                    sideNote: side,
                    searchFields: [PaletteField(label: "Command", value: "\(name) \(run)")],
                    facts: [PaletteFact("Goes to", side), PaletteFact("From", cfg)],
                    previewKind: "Action · commands",
                    previewTitle: "Command",
                    previewText: run,
                    previewIsCode: true,
                    target: .termAction(id: "savedCmd", arg: id),
                    wsPath: nil,
                    mrURL: nil,
                    mrRef: nil,
                    ciPrompt: nil,
                    centerName: nil,
                    recency: 0
                ))
            }
        }

        // Cross-floor native actions (always available from Center, Basement, Pipe, Chat, L1)
        func appAct(_ id: String, _ group: String, _ title: String, _ icon: String, _ shortcut: String, _ desc: String) -> PaletteItem {
            PaletteItem(
                id: "appAct:\(id)",
                kind: .action,
                group: group,
                title: title,
                subtitle: "",
                icon: icon,
                statusLabel: nil,
                statusTone: nil,
                shortcut: shortcut,
                sideNote: "",
                searchFields: [PaletteField(label: "Action", value: "\(title) \(desc)")],
                facts: shortcut.isEmpty ? [] : [PaletteFact("Shortcut", shortcut)],
                previewKind: "Action · \(group.lowercased())",
                previewTitle: "Description",
                previewText: desc,
                previewIsCode: false,
                target: .appAction(id: id),
                wsPath: nil,
                mrURL: nil,
                mrRef: nil,
                ciPrompt: nil,
                centerName: nil,
                recency: 0
            )
        }

        out.append(contentsOf: [
            appAct("goCenter", "Go to", "Greenlight Center", "arrow-up", "⌘⇧G", "Rides up to the dashboard and Chief chat."),
            appAct("goRunway", "Go to", "Runway", "bolt", "", "Shows your goals and the answers they need."),
            appAct("goBasement", "Go to", "Basement (Terminal)", "terminal", "⌘⇧T", "Switches to the terminal window with the sidebar."),
            appAct("toggleChat", "Center", "Show / Hide Chat", "panel", "⌘⇧C", "Toggles Chief's chat pane on Greenlight Center."),
            appAct("toggleLive", "Center", "Live Voice Chat", "waveform", "⌘⇧L", "Starts or stops live voice conversation with Chief."),
            appAct("inbox", "Center", "Inbox / Questions", "bell", "", "Opens questions waiting for your answer."),
            appAct("dashOverview", "Center", "Switch Center to Overview", "hex", "", "Shows the workspace honeycomb board in Greenlight Center."),
            appAct("dashList", "Center", "Switch Center to List view", "file-text", "", "Shows workspaces in a dense list in Greenlight Center."),
            appAct("rescan", "Center", "Rescan workspaces now", "refresh", "", "Refreshes GitLab, GitHub and workspace states across connected hosts."),
            appAct("reloadDash", "Center", "Reload Dashboard", "refresh", "⌘R", "Reloads the active Greenlight Center web view."),
            appAct("openProjects", "Go to", "Open Projects…", "folder", "⌘⇧N", "Choose which projects to show in this window or a new window."),
            appAct("newWindow", "Go to", "New Window", "window", "⌘N", "Opens another \(currentFloor == "center" ? "Greenlight Center" : "terminal") window."),
            appAct("newL1", "Go to", "New Greenlight Center Window", "window", "", "Opens an additional Greenlight Center window with its own Chief."),
            appAct("settings", "Go to", "Settings…", "settings", "⌘,", "Opens Settings over the floor you're on."),
            appAct("appearanceAuto", "Go to", "Appearance: System", "contrast", "", "Follows macOS light or dark appearance across every floor."),
            appAct("appearanceLight", "Go to", "Appearance: Light", "contrast", "", "Switches Greenlight to Light appearance."),
            appAct("appearanceDark", "Go to", "Appearance: Dark", "contrast", "", "Switches Greenlight to Dark appearance."),
            appAct("reportBug", "Go to", "Report a Bug…", "alert", "", "Previews and files a privacy-checked diagnostic bug report."),
        ])

        return out
    }
}

/// What the forge calls it: a GitHub ref is `#12`, a GitLab one `!12`.
func mrWord(_ ref: String?) -> String { ref?.hasPrefix("#") == true ? "PR" : "MR" }
