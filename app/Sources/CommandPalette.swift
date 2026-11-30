import AppKit
import Carbon
import SwiftUI

// MARK: - Unified Cross-Floor Command Palette (⌘J / ⌘⇧P, DESIGN.md §10.15)

/// Search scope tabs shown under the palette input (hidden in `>` actions mode).
enum PaletteScope: String, CaseIterable, Identifiable, Sendable {
    case all, tab, ws, host, action
    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "All"
        case .tab: return "Terminals"
        case .ws: return "Workspaces"
        case .host: return "Hosts"
        case .action: return "Actions"
        }
    }

    func matches(_ kind: PaletteKind) -> Bool {
        switch self {
        case .all: return true
        case .tab: return kind == .tab
        case .ws: return kind == .ws || kind == .project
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
    case tab, ws, host, project, port, setting, action

    var kindLabel: String {
        switch self {
        case .tab: return "Terminal"
        case .ws: return "Workspace"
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
    case showTab(key: String, ws: String, split: Bool)
    case openWorkspace(path: String, newSet: Bool, split: Bool)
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

struct PaletteItem: Identifiable, Equatable, Sendable {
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
    let wsPath: String?
    let mrURL: String?
    let mrRef: String?
    let ciPrompt: String?
    let centerName: String?
    let recency: Double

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

    /// Target executed on ⌘↵ (new set of tabs for workspaces/tabs/hosts, close tunnel for ports, else primary).
    var cmdEnterTarget: PaletteActionTarget {
        if kind == .port, case let .openPort(h, p) = target { return .closePort(host: h, port: p) }
        if kind == .host, let ws = wsPath { return .openHost(hostKey: ws, newSet: true, split: false) }
        if (kind == .ws || kind == .tab), let ws = wsPath, !ws.isEmpty { return .openWorkspace(path: ws, newSet: true, split: false) }
        return target
    }

    /// Target executed on ⌥↵ (jump and split right in Basement).
    var optEnterTarget: PaletteActionTarget {
        switch target {
        case let .showTab(key, ws, _): return .showTab(key: key, ws: ws, split: true)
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
func paletteFuzzy(_ query: String, _ target: String) -> PaletteFuzzyMatch? {
    let q = Array(query.lowercased())
    if q.isEmpty { return PaletteFuzzyMatch(score: 0, hits: []) }
    let chars = Array(target.lowercased())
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

private func isPaletteBoundary(_ ch: Character) -> Bool {
    ch.isWhitespace || ch == "/" || ch == "_" || ch == "." || ch == "-" || ch == ":"
}

private func paletteSnippet(_ text: String, matchStart: Int, matchLen: Int) -> String {
    let chars = Array(text)
    let lo = max(0, matchStart - 12)
    let hi = min(chars.count, matchStart + matchLen + 28)
    let slice = String(chars[lo..<hi]).replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression)
    return (lo > 0 ? "…" : "") + slice
}

// MARK: - Pure Item Builder (Cross-Floor Data Assembly)

enum PaletteBuilder {
    static let groupOrder = ["needs", "tab", "ws", "project", "host", "port", "setting", "This tab", "Commands", "Basement", "Center", "Go to"]

    static func groupTitle(_ group: String) -> String {
        switch group {
        case "needs": return "Needs you"
        case "tab": return "Recent terminals"
        case "ws": return "Workspaces"
        case "project": return "Projects"
        case "host": return "Hosts"
        case "port": return "Forwarded ports"
        case "setting": return "Settings"
        default: return group
        }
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
        liveHostMetrics: [String: HostMetricsSnapshot] = [:]
    ) -> [PaletteItem] {
        var out: [PaletteItem] = []

        // Index trees by path & name so we merge puck + tree metadata cleanly.
        let rawTrees = (treesObj?["trees"] as? [[String: Any]]) ?? []
        var treeByPath: [String: [String: Any]] = [:]
        var treeByName: [String: [String: Any]] = [:]
        for t in rawTrees {
            if let p = t["path"] as? String, !p.isEmpty { treeByPath[p] = t }
            if let n = t["name"] as? String, !n.isEmpty { treeByName[n] = t }
        }
        var puckByPath: [String: [String: Any]] = [:]
        for p in pucks {
            if let path = p["path"] as? String, !path.isEmpty { puckByPath[path] = p }
        }

        // Index open tabs by workspace path for preview facts & lastLines.
        let rawTabs = (termSnap?["tabs"] as? [[String: Any]]) ?? []
        var tabsByWs: [String: [[String: Any]]] = [:]
        for t in rawTabs {
            let ws = t["ws"] as? String ?? ""
            tabsByWs[ws, default: []].append(t)
        }

        // 1. Workspaces & MRs (merge pucks + any non-dir trees not already in pucks)
        var seenWsPaths = Set<String>()
        var seenWsNames = Set<String>()
        var wsRecords: [(puck: [String: Any]?, tree: [String: Any]?)] = []
        for p in pucks {
            let path = p["path"] as? String ?? ""
            let name = p["name"] as? String ?? ""
            if !path.isEmpty { seenWsPaths.insert(path) }
            if !name.isEmpty { seenWsNames.insert(name) }
            wsRecords.append((p, (!path.isEmpty ? treeByPath[path] : nil) ?? (!name.isEmpty ? treeByName[name] : nil)))
        }
        for t in rawTrees {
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
        for t in rawTabs {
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
            rawTrees: rawTrees,
            rawTabs: rawTabs,
            hostMetrics: mergedMetrics
        ))

        // 5. Active forwarded ports
        out.append(contentsOf: buildPortItems(forwardedPorts: forwardedPorts, localHostLabel: localHostLabel))

        // 6. Settings panes
        out.append(contentsOf: buildSettingsItems(settingsMac: settingsMac, settingsGl: settingsGl, primaryHost: primaryHost))

        // 7. Cross-floor + Basement + Saved commands actions
        out.append(contentsOf: buildActionItems(termSnap: termSnap, currentFloor: currentFloor))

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

        let repo = (puck?["repo"] as? String) ?? (tree?["project"] as? String) ?? ""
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
        addField("Repo", repo)
        addField("Branch", branch)
        addField("Goal", goal)
        addField("Status", why)
        addField("State", status?.label)
        addField("Agent", agentType)
        addField("Host", hostShown)
        addField("Path", path)
        if let mrRef, !mrRef.isEmpty {
            let digits = mrRef.trimmingCharacters(in: CharacterSet.decimalDigits.inverted)
            addField("MR", digits.isEmpty ? mrRef : "\(mrRef) \(digits)")
        }
        addField("MR", mrTitle)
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
            facts.append(PaletteFact("MR", stText.isEmpty ? mrRef : "\(mrRef) · \(stText)"))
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
        let repo = (puck?["repo"] as? String) ?? (tree?["project"] as? String) ?? ""

        var fields: [PaletteField] = []
        for t in paneTitles where !t.isEmpty { fields.append(PaletteField(label: "Pane", value: t)) }
        for c in cwds where !c.isEmpty { fields.append(PaletteField(label: "Folder", value: c)) }
        if !wsLabel.isEmpty { fields.append(PaletteField(label: "Workspace", value: wsLabel)) }
        if !branch.isEmpty { fields.append(PaletteField(label: "Branch", value: branch)) }
        if !repo.isEmpty { fields.append(PaletteField(label: "Repo", value: repo)) }
        if let mrRef = mr?["ref"] as? String, !mrRef.isEmpty { fields.append(PaletteField(label: "MR", value: mrRef)) }
        if let mrTitle = mr?["title"] as? String, !mrTitle.isEmpty { fields.append(PaletteField(label: "MR", value: mrTitle)) }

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
            target: .showTab(key: key, ws: ws, split: false),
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
            previewText: "Shows workspaces from every configured project across Greenlight Center and the Basement.",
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
                previewText: "Filters Greenlight Center and the Basement to \(name).",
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
        hostMetrics: [String: HostMetricsSnapshot]
    ) -> [PaletteItem] {
        var names: [String] = ["local"]
        if !isLocalHost(primaryHost), !names.contains(primaryHost) { names.append(primaryHost) }
        for h in sshHosts where !h.isEmpty && !names.contains(h) { names.append(h) }

        return names.map { h in
            let local = isLocalHost(h)
            let isPrimary = local ? isLocalHost(primaryHost) : h == primaryHost
            let canonicalTag = "@\(local ? "local" : h)"
            // terminal.html's HOMES uses "" for the primary GREENLIGHT_HOST and "@<name>" for all other hosts.
            let hostKey = isPrimary ? "" : canonicalTag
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

    private static func buildActionItems(termSnap: [String: Any]?, currentFloor: String) -> [PaletteItem] {
        var out: [PaletteItem] = []

        // Basement tab-local actions reported by term.paletteSnapshot()
        if let rawActs = termSnap?["actions"] as? [[String: Any]] {
            for a in rawActs {
                guard let id = a["id"] as? String, let title = a["title"] as? String else { continue }
                let group = (a["group"] as? String) ?? "Basement"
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
                    searchFields: [PaletteField(label: "Action", value: "\(title) \(desc)")],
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

        // Saved .greenlight.json commands from Basement snapshot
        if let rawCmds = termSnap?["commands"] as? [[String: Any]] {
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
            appAct("goBasement", "Go to", "Basement (Terminal)", "terminal", "⌘⇧T", "Switches to the terminal window with the sidebar."),
            appAct("toggleChat", "Center", "Show / Hide Chat", "panel", "⌘⇧C", "Toggles Chief's chat pane on Greenlight Center."),
            appAct("toggleLive", "Center", "Live Voice Chat", "waveform", "⌘⇧L", "Starts or stops live voice conversation with Chief."),
            appAct("inbox", "Center", "Inbox / Questions", "bell", "", "Opens questions waiting for your answer."),
            appAct("newTask", "Center", "New task…", "plus", "", "Describes a new task to launch a workspace and agent from Center."),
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

// MARK: - Palette State & Ranking Model

final class PaletteModel: ObservableObject {
    @Published var query: String = "" {
        didSet { handleQueryChange() }
    }
    @Published var scope: PaletteScope = .all {
        didSet { recompute() }
    }
    @Published var actionsMode: Bool = false {
        didSet { recompute() }
    }
    @Published var selectedIndex: Int = 0
    @Published var ranked: [PaletteRankedItem] = []
    @Published var showPreview: Bool = true
    @Published var focusTick: Int = 0

    var allItems: [PaletteItem] = [] {
        didSet { recompute() }
    }

    var onExecute: ((PaletteActionTarget) -> Void)?
    var onClose: (() -> Void)?

    private var suppressQuerySideEffect = false

    func reset(items: [PaletteItem], actionsMode: Bool = false, showPreview: Bool = true) {
        self.allItems = items
        self.showPreview = showPreview
        suppressQuerySideEffect = true
        self.query = ""
        suppressQuerySideEffect = false
        self.scope = .all
        self.actionsMode = actionsMode
        self.selectedIndex = 0
        recompute()
        self.focusTick &+= 1
    }

    var selectedItem: PaletteRankedItem? {
        guard ranked.indices.contains(selectedIndex) else { return nil }
        return ranked[selectedIndex]
    }

    var topHit: PaletteRankedItem? {
        ranked.first?.isTopHit == true ? ranked.first : nil
    }

    var trimmedQuery: String {
        query.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var canRunDWIM: Bool {
        ranked.isEmpty && !trimmedQuery.isEmpty && !actionsMode
    }

    func moveSelection(_ delta: Int) {
        guard !ranked.isEmpty else { selectedIndex = 0; return }
        selectedIndex = (selectedIndex + delta + ranked.count) % ranked.count
    }

    func cycleScope(reverse: Bool = false) {
        guard !actionsMode else { return }
        scope = scope.next(reverse: reverse)
    }

    func exitActionsModeIfEmpty() -> Bool {
        guard actionsMode, query.isEmpty else { return false }
        actionsMode = false
        return true
    }

    /// Esc clears a non-empty query first; on empty query it closes the palette.
    func handleEscape() {
        if !query.isEmpty {
            query = ""
        } else {
            onClose?()
        }
    }

    func executeSelected(cmd: Bool = false, opt: Bool = false) {
        if let sel = selectedItem {
            let target: PaletteActionTarget
            if sel.item.kind == .action || sel.item.kind == .setting || sel.item.kind == .project {
                target = sel.item.target
            } else if cmd {
                target = sel.item.cmdEnterTarget
            } else if opt {
                target = sel.item.optEnterTarget
            } else {
                target = sel.item.target
            }
            execute(target)
        } else if canRunDWIM {
            execute(.dwim(text: trimmedQuery))
        }
    }

    func execute(_ target: PaletteActionTarget) {
        onClose?()
        onExecute?(target)
    }

    /// Handles navigation and command shortcuts while PalettePanel is key; returns true if consumed.
    /// Intentionally never captures ⌘K (clear screen & scrollback).
    func handleKey(_ e: NSEvent) -> Bool {
        let mods = e.modifierFlags.intersection([.command, .control, .option, .shift])
        let code = Int(e.keyCode)
        let ch = e.charactersIgnoringModifiers?.lowercased() ?? ""

        if (code == kVK_DownArrow && mods.isEmpty) || (mods == .control && ch == "n") {
            moveSelection(1)
            return true
        }
        if (code == kVK_UpArrow && mods.isEmpty) || (mods == .control && ch == "p") {
            moveSelection(-1)
            return true
        }
        if code == kVK_Return || code == kVK_ANSI_KeypadEnter {
            executeSelected(cmd: mods.contains(.command), opt: mods.contains(.option))
            return true
        }
        if code == kVK_Tab && !actionsMode && (mods.isEmpty || mods == .shift) {
            cycleScope(reverse: mods == .shift)
            return true
        }
        if code == kVK_Escape {
            handleEscape()
            return true
        }
        if code == kVK_Delete && mods.isEmpty && exitActionsModeIfEmpty() {
            return true
        }
        if mods == .command && ch == "j" {
            onClose?()
            return true
        }
        if mods == [.command, .shift] && ch == "p" {
            if actionsMode && query.isEmpty {
                onClose?()
            } else {
                actionsMode = true
            }
            return true
        }
        if mods == .command && (ch == "f" || ch == "o"), let top = topHit {
            let want = ch == "f" ? "⌘F" : "⌘O"
            if let mv = top.item.moves().first(where: { $0.shortcut == want }) {
                execute(mv.target)
                return true
            }
        }
        return false
    }

    private func handleQueryChange() {
        if suppressQuerySideEffect { return }
        if !actionsMode, query.hasPrefix(">") {
            suppressQuerySideEffect = true
            query = String(query.dropFirst())
            suppressQuerySideEffect = false
            actionsMode = true
            return
        }
        recompute()
    }

    func recompute() {
        let raw = query
        let compact = raw.lowercased().filter { !$0.isWhitespace }
        let words = raw.lowercased().split(whereSeparator: \.isWhitespace).map(String.init)

        let candidates: [PaletteItem]
        if actionsMode {
            candidates = allItems.filter { $0.kind == .action || $0.kind == .setting }
        } else if scope == .all {
            if compact.isEmpty {
                candidates = allItems.filter { $0.kind != .action && $0.kind != .setting }
            } else {
                candidates = allItems
            }
        } else {
            candidates = allItems.filter { scope.matches($0.kind) }
        }

        var scored: [PaletteRankedItem] = []
        scored.reserveCapacity(candidates.count)

        for item in candidates {
            if compact.isEmpty {
                scored.append(PaletteRankedItem(item: item, score: item.recency, hitIndices: [], viaField: nil, isTopHit: false))
                continue
            }

            let titleMatch = paletteFuzzy(compact, item.title)
            let subMatch = titleMatch == nil ? paletteFuzzy(compact, "\(item.title) \(item.subtitle)") : nil
            let fuzzyScore: Double? = titleMatch.map { $0.score + 5.0 } ?? subMatch?.score

            var fieldScore: Double? = nil
            var via: String? = nil
            if !words.isEmpty {
                let joined = item.searchFields.map { $0.value.lowercased() }.joined(separator: " ")
                if words.allSatisfy({ joined.contains($0) }),
                   let firstIdx = item.searchFields.firstIndex(where: { $0.value.lowercased().contains(words[0]) }) {
                    let wordScore = words.reduce(0.0) { $0 + Double(4 * $1.count - 3) } - Double(firstIdx) / 100.0
                    let f = item.searchFields[firstIdx]
                    let lower = f.value.lowercased()
                    let matchOffset = lower.range(of: words[0]).map { lower.distance(from: lower.startIndex, to: $0.lowerBound) } ?? 0
                    fieldScore = wordScore
                    via = "\(f.label): \(paletteSnippet(f.value, matchStart: matchOffset, matchLen: words[0].count))"
                }
            }

            if fuzzyScore == nil && fieldScore == nil { continue }
            if let fs = fuzzyScore, fieldScore.map({ fs >= $0 }) ?? true {
                scored.append(PaletteRankedItem(item: item, score: fs, hitIndices: titleMatch?.hits ?? [], viaField: nil, isTopHit: false))
            } else if let hs = fieldScore {
                scored.append(PaletteRankedItem(item: item, score: hs, hitIndices: [], viaField: via, isTopHit: false))
            }
        }

        var ordered: [PaletteRankedItem]
        if !compact.isEmpty {
            scored.sort { a, b in
                if a.score != b.score { return a.score > b.score }
                return a.item.title.localizedCaseInsensitiveCompare(b.item.title) == .orderedAscending
            }
            if let first = scored.first {
                let rest = Array(scored.dropFirst())
                let top = PaletteRankedItem(item: first.item, score: first.score, hitIndices: first.hitIndices, viaField: first.viaField, isTopHit: true)
                ordered = [top] + groupSorted(rest)
            } else {
                ordered = []
            }
        } else {
            // Unfiltered order: group by PaletteBuilder.groupOrder, cap recent terminals to 5 in All scope.
            var grouped = groupSorted(scored)
            if !actionsMode && scope == .all {
                var tabCount = 0
                grouped = grouped.filter {
                    if $0.item.kind != .tab { return true }
                    tabCount += 1
                    return tabCount <= 5
                }
            }
            ordered = grouped
        }

        ranked = Array(ordered.prefix(60))
        selectedIndex = ranked.isEmpty ? 0 : min(selectedIndex, ranked.count - 1)
    }

    private func groupSorted(_ list: [PaletteRankedItem]) -> [PaletteRankedItem] {
        var result: [PaletteRankedItem] = []
        var seen = Set<String>()
        for g in PaletteBuilder.groupOrder {
            var bucket = list.filter { $0.item.group == g }
            if g == "tab" && query.isEmpty {
                bucket.sort { $0.item.recency > $1.item.recency }
            }
            result.append(contentsOf: bucket)
            seen.insert(g)
        }
        let extra = list.filter { !seen.contains($0.item.group) }
        result.append(contentsOf: extra)
        return result
    }
}

// MARK: - Panel Frame Geometry (DESIGN.md §10.15)

/// Computes the Spotlight-style floating frame: 880pt wide with preview (dropping to 640pt below 720pt), at 20% from the top of the host window.
func paletteFrame(host: NSRect?, screen: NSRect, height: CGFloat = 500) -> (frame: NSRect, withPreview: Bool) {
    let anchor = host.flatMap { $0.width > 100 && $0.height > 100 ? $0 : nil } ?? screen
    let withPreview = anchor.width >= 720 && screen.width >= 920
    let targetW: CGFloat = withPreview ? 880 : min(640, max(440, anchor.width - DS.Space.s32))
    let w = min(targetW, max(440, screen.width - DS.Space.s32))
    let h = min(height, max(320, screen.height - DS.Space.s64))
    let rawX = anchor.midX - w / 2
    let x = max(screen.minX + DS.Space.s16, min(rawX, screen.maxX - w - DS.Space.s16))
    let rawTop = anchor.maxY - anchor.height * 0.20
    let rawY = rawTop - h
    let y = max(screen.minY + DS.Space.s16, min(rawY, screen.maxY - h - DS.Space.s16))
    return (NSRect(x: x.rounded(), y: y.rounded(), width: w.rounded(), height: h.rounded()), withPreview)
}

// MARK: - Floating Borderless Key Panel

final class PalettePanel: NSPanel {
    var onDismiss: (() -> Void)?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: 880, height: 500),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        isFloatingPanel = true
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        animationBehavior = .none
        hidesOnDeactivate = true
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        isMovableByWindowBackground = false
    }

    override func resignKey() {
        super.resignKey()
        if isVisible { onDismiss?() }
    }

    override func cancelOperation(_ sender: Any?) {
        onDismiss?()
    }
}

// MARK: - SwiftUI View (DESIGN.md §10.15)

struct CommandPaletteView: View {
    @ObservedObject var model: PaletteModel
    @ObservedObject var core: Core
    @FocusState private var searchFocused: Bool

    private var raisedBg: Color { Color(DS.Palette.bgRaised, dark: isDark) }
    private var sunkenBg: Color { Color(DS.Palette.bgSunken, dark: isDark) }
    private var activeBg: Color { Color(DS.Palette.elementActive, dark: isDark) }
    private var restBg: Color { Color(DS.Palette.elementRest, dark: isDark) }
    private var hoverBg: Color { Color(DS.Palette.elementHover, dark: isDark) }

    var body: some View {
        let _ = core.look
        let shape = RoundedRectangle(cornerRadius: DS.Radius.lg)
        VStack(spacing: 0) {
            inputBar
            Rectangle().fill(line).frame(height: 1)
            if !model.actionsMode {
                scopeBar
                Rectangle().fill(line).frame(height: 1)
            }
            HStack(spacing: 0) {
                resultsPane
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                if model.showPreview {
                    Rectangle().fill(line).frame(width: 1)
                    previewPane
                        .frame(width: 280)
                        .frame(maxHeight: .infinity)
                }
            }
            Rectangle().fill(line).frame(height: 1)
            footerBar
        }
        .background(shape.fill(raisedBg))
        .overlay(shape.strokeBorder(line, lineWidth: 1))
        .clipShape(shape)
        .onAppear { searchFocused = true }
        .onChange(of: model.focusTick) { searchFocused = true }
    }

    // MARK: Input bar (44pt height, title-sm)

    private var inputBar: some View {
        HStack(spacing: DS.Space.s8) {
            if model.actionsMode {
                Text(">")
                    .font(ds(DS.TypeRole.label, mono: true))
                    .foregroundColor(Color(accentSet.fg, dark: isDark))
                    .frame(width: DS.Space.s16, alignment: .center)
                    .padding(.vertical, DS.Space.s2)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(Color(accentSet.subtle, dark: isDark)))
            } else {
                Image(ds: "search", size: iconSize(DS.TypeRole.body.size))
                    .foregroundColor(faint)
                    .frame(width: DS.Space.s16, alignment: .center)
                    .accessibilityHidden(true)
            }
            TextField(
                model.actionsMode ? "Run an action across Greenlight" : "Jump to a workspace, terminal, host or action…",
                text: $model.query
            )
            .textFieldStyle(.plain)
            .font(ds(DS.TypeRole.titleSm))
            .foregroundColor(fg)
            .focused($searchFocused)
            .accessibilityLabel("Command palette search")

            if model.actionsMode {
                Text("⌫ back to Jump")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(dim)
            } else if !model.trimmedQuery.isEmpty {
                Text("\(model.ranked.count) match\(model.ranked.count == 1 ? "" : "es")")
                    .font(ds(DS.TypeRole.caption).monospacedDigit())
                    .foregroundColor(dim)
            }
            if !model.query.isEmpty {
                Button { model.query = "" } label: {
                    Image(ds: "clear", size: iconSize(DS.TypeRole.label.size))
                        .foregroundColor(faint)
                        .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Clear search")
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.barHeight)
    }

    // MARK: Scope tabs

    private var scopeBar: some View {
        HStack(spacing: DS.Space.s4) {
            ForEach(PaletteScope.allCases) { sc in
                let selected = model.scope == sc
                Button {
                    model.scope = sc
                } label: {
                    Text(sc.label)
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(selected ? fg : dim)
                        .padding(.horizontal, DS.Space.s8)
                        .frame(height: DS.Layout.controlHeightSm)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(selected ? activeBg : Color.clear))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(sc.label) scope\(selected ? ", selected" : "")")
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, DS.Space.s12)
        .padding(.vertical, DS.Space.s4)
    }

    // MARK: Results list

    private var resultsPane: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: DS.Space.s2) {
                    if model.ranked.isEmpty {
                        emptyState
                    } else {
                        let counts = groupCounts()
                        ForEach(Array(model.ranked.enumerated()), id: \.element.id) { idx, entry in
                            if let header = sectionHeader(at: idx, counts: counts) {
                                HStack(spacing: DS.Space.s8) {
                                    Text(header.title)
                                        .font(ds(DS.TypeRole.label))
                                        .foregroundColor(dim)
                                    Spacer(minLength: 0)
                                    if let c = header.count {
                                        Text("\(c)")
                                            .font(ds(DS.TypeRole.caption).monospacedDigit())
                                            .foregroundColor(faint)
                                    }
                                }
                                .padding(.horizontal, DS.Space.s12)
                                .padding(.top, idx == 0 ? DS.Space.s4 : DS.Space.s8)
                                .padding(.bottom, DS.Space.s2)
                            }
                            if entry.isTopHit {
                                topHitRow(entry, index: idx)
                                    .id(entry.id)
                            } else {
                                resultRow(entry, index: idx)
                                    .id(entry.id)
                            }
                        }
                    }
                }
                .padding(.vertical, DS.Space.s8)
                .padding(.horizontal, DS.Space.s4)
            }
            .onChange(of: model.selectedIndex) {
                if let sel = model.selectedItem {
                    proxy.scrollTo(sel.id, anchor: .center)
                }
            }
        }
    }

    private func groupCounts() -> [String: Int] {
        var counts: [String: Int] = [:]
        for entry in model.ranked where !entry.isTopHit {
            counts[entry.item.group, default: 0] += 1
        }
        return counts
    }

    private func sectionHeader(at idx: Int, counts: [String: Int]) -> (title: String, count: Int?)? {
        let entry = model.ranked[idx]
        if entry.isTopHit { return ("Top hit", nil) }
        let prevGroup: String? = idx > 0 && !model.ranked[idx - 1].isTopHit ? model.ranked[idx - 1].item.group : nil
        if prevGroup == entry.item.group { return nil }
        return (PaletteBuilder.groupTitle(entry.item.group), counts[entry.item.group])
    }

    private func topHitRow(_ entry: PaletteRankedItem, index: Int) -> some View {
        let selected = index == model.selectedIndex
        let shape = RoundedRectangle(cornerRadius: DS.Radius.md)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                rowIcon(entry.item)
                Text(highlightedTitle(entry.item.title, hits: entry.hitIndices))
                    .font(ds(DS.TypeRole.body))
                    .foregroundColor(fg)
                    .lineLimit(1)
                    .truncationMode(.tail)
                let subText = entry.viaField ?? [entry.item.kind.kindLabel.lowercased(), entry.item.subtitle].filter { !$0.isEmpty }.joined(separator: " · ")
                if !subText.isEmpty {
                    Text(subText)
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(dim)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                Spacer(minLength: DS.Space.s4)
                if let label = entry.item.statusLabel, let tone = entry.item.statusTone {
                    statusPill(label: label, tone: tone)
                }
            }
            HStack(spacing: DS.Space.s8) {
                ForEach(entry.item.moves()) { mv in
                    Button {
                        model.execute(mv.target)
                    } label: {
                        HStack(spacing: DS.Space.s4) {
                            Text(mv.label)
                                .font(ds(DS.TypeRole.label))
                            if !mv.shortcut.isEmpty {
                                Text(mv.shortcut)
                                    .font(ds(DS.TypeRole.caption))
                                    .opacity(0.85)
                            }
                        }
                        .foregroundColor(mv.isPrimary ? Color(accentSet.onSolid, dark: isDark) : fg)
                        .padding(.horizontal, DS.Space.s8)
                        .frame(height: DS.Layout.controlHeightSm)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(mv.isPrimary ? Color(accentSet.solid, dark: isDark) : restBg))
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.leading, DS.Space.s24)
        }
        .padding(.horizontal, DS.Space.s8)
        .padding(.vertical, DS.Space.s8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(shape.fill(selected ? activeBg : restBg))
        .contentShape(shape)
        .onTapGesture { model.execute(entry.item.target) }
        .onHover { over in if over { model.selectedIndex = index } }
    }

    private func resultRow(_ entry: PaletteRankedItem, index: Int) -> some View {
        let selected = index == model.selectedIndex
        let shape = RoundedRectangle(cornerRadius: DS.Radius.sm)
        // Per DESIGN.md §10.15: status shows once per row — under "Needs you" there is no redundant status pill.
        let showPill = entry.item.statusLabel != nil && entry.item.statusTone != nil && entry.item.group != "needs"
        return HStack(spacing: DS.Space.s8) {
            rowIcon(entry.item)
            Text(highlightedTitle(entry.item.title, hits: entry.hitIndices))
                .font(ds(DS.TypeRole.body))
                .foregroundColor(fg)
                .lineLimit(1)
                .truncationMode(.tail)
            let subText = entry.viaField ?? entry.item.subtitle
            if !subText.isEmpty {
                Text(subText)
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            Spacer(minLength: DS.Space.s4)
            if showPill, let label = entry.item.statusLabel, let tone = entry.item.statusTone {
                statusPill(label: label, tone: tone)
            }
            if !entry.item.sideNote.isEmpty {
                Text(entry.item.sideNote)
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
                    .lineLimit(1)
            }
            if !entry.item.shortcut.isEmpty {
                kbdChip(entry.item.shortcut)
            }
        }
        .padding(.horizontal, DS.Space.s8)
        .frame(height: DS.Layout.controlHeightLg)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(shape.fill(selected ? activeBg : Color.clear))
        .contentShape(shape)
        .onTapGesture { model.execute(entry.item.target) }
        .onHover { over in if over { model.selectedIndex = index } }
    }

    private func rowIcon(_ item: PaletteItem) -> some View {
        let tint: Color = item.statusTone?.iconColor ?? dim
        return Image(ds: item.icon, size: iconSize(DS.TypeRole.body.size))
            .foregroundColor(tint)
            .frame(width: DS.Space.s16, alignment: .center)
            .accessibilityHidden(true)
    }

    private func statusPill(label: String, tone: PaletteStatusTone) -> some View {
        HStack(spacing: DS.Space.s4) {
            Image(ds: tone.iconName, size: iconSize(DS.TypeRole.caption.size, scaled: false))
                .accessibilityHidden(true)
            Text(label)
                .font(ds(DS.TypeRole.labelSm))
        }
        .foregroundColor(Color(tone.fgToken, dark: isDark))
        .padding(.horizontal, DS.Space.s8)
        .frame(height: 20)
        .background(RoundedRectangle(cornerRadius: DS.Radius.full).fill(Color(tone.bgToken, dark: isDark)))
    }

    private func kbdChip(_ text: String) -> some View {
        Text(text)
            .font(ds(DS.TypeRole.caption))
            .foregroundColor(dim)
            .padding(.horizontal, DS.Space.s4)
            .padding(.vertical, DS.Space.s2)
            .background(RoundedRectangle(cornerRadius: DS.Radius.xs).strokeBorder(edge, lineWidth: 1))
    }

    private func highlightedTitle(_ title: String, hits: [Int]) -> AttributedString {
        guard !hits.isEmpty else { return AttributedString(title) }
        let at = Set(hits)
        var out = AttributedString()
        for (i, ch) in title.enumerated() {
            var part = AttributedString(String(ch))
            if at.contains(i) { part.font = ds(DS.TypeRole.strong) }
            out += part
        }
        return out
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Text(model.trimmedQuery.isEmpty ? "Nothing here yet." : "No matches for \"\(model.trimmedQuery)\"")
                .font(ds(DS.TypeRole.strong))
                .foregroundColor(fg)
            if model.actionsMode {
                Text("Press ⌫ to return to Jump.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            } else if model.canRunDWIM {
                Text("Press ↵ to run with Greenlight or ask \(core.name) (e.g. \"park the red ones\", \"hold #42\").")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
                    .fixedSize(horizontal: false, vertical: true)
                Button {
                    model.execute(.dwim(text: model.trimmedQuery))
                } label: {
                    HStack(spacing: DS.Space.s4) {
                        Image(ds: "sparkles", size: iconSize(DS.TypeRole.label.size))
                            .accessibilityHidden(true)
                        Text("Run \"\(model.trimmedQuery)\"")
                            .font(ds(DS.TypeRole.label))
                            .lineLimit(1)
                            .truncationMode(.tail)
                        kbdChip("↵")
                    }
                    .foregroundColor(fg)
                    .padding(.horizontal, DS.Space.s12)
                    .frame(height: DS.Layout.controlHeightMd)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(hoverBg))
                }
                .buttonStyle(.plain)
            } else if model.scope != .all {
                Text("Press ⇥ to widen the scope to All.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            } else {
                Text("Type > for actions.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            }
        }
        .padding(DS.Space.s16)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: Right preview pane (DESIGN.md §10.15)

    private var previewPane: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if let item = model.selectedItem?.item {
                    Text(item.previewKind)
                        .font(ds(DS.TypeRole.labelSm))
                        .foregroundColor(dim)

                    if !item.facts.isEmpty {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            ForEach(Array(item.facts.enumerated()), id: \.offset) { _, fact in
                                HStack(alignment: .top, spacing: DS.Space.s8) {
                                    Text(fact.label)
                                        .font(ds(DS.TypeRole.caption))
                                        .foregroundColor(faint)
                                        .frame(width: 68, alignment: .leading)
                                    Text(fact.value)
                                        .font(ds(DS.TypeRole.label))
                                        .foregroundColor(fact.tone.map { Color($0.fgToken, dark: isDark) } ?? fg)
                                        .lineLimit(2)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                        }
                    }

                    if !item.previewText.isEmpty {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            if !item.previewTitle.isEmpty {
                                Text(item.previewTitle)
                                    .font(ds(DS.TypeRole.labelSm))
                                    .foregroundColor(dim)
                            }
                            if item.previewIsCode {
                                Text(item.previewText)
                                    .font(ds(DS.TypeRole.code, mono: true))
                                    .foregroundColor(fg)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(DS.Space.s8)
                                    .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(sunkenBg))
                                    .fixedSize(horizontal: false, vertical: true)
                            } else {
                                Text(item.previewText)
                                    .font(ds(DS.TypeRole.bodyCopy))
                                    .foregroundColor(dim)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                } else {
                    Text("Select a result to preview its details.")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                }
            }
            .padding(DS.Space.s12)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    // MARK: Footer hints

    private var footerBar: some View {
        HStack(spacing: DS.Space.s12) {
            if model.actionsMode {
                let side = model.selectedItem?.item.sideNote ?? ""
                hintPair("↵", side.isEmpty ? "Run" : side)
                Text("Every action lists its shortcut")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
                Spacer(minLength: 0)
            } else if !model.trimmedQuery.isEmpty {
                hintPair("↵", model.canRunDWIM ? "Run with Greenlight" : "Jump")
                if !model.canRunDWIM {
                    hintPair("⌥↵", "Split right")
                }
                Spacer(minLength: 0)
                Text("Esc clears · Esc again closes")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
            } else {
                hintPair("↵", "Jump")
                hintPair("⌘↵", "New set")
                hintPair("⌥↵", "Split right")
                hintPair("⇥", "Scope")
                Spacer(minLength: 0)
                HStack(spacing: DS.Space.s4) {
                    Text("Type")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                    kbdChip(">")
                    Text("for actions")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                }
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.footerHeight)
    }

    private func hintPair(_ key: String, _ label: String) -> some View {
        HStack(spacing: DS.Space.s4) {
            kbdChip(key)
            Text(label)
                .font(ds(DS.TypeRole.caption))
                .foregroundColor(dim)
        }
    }
}
