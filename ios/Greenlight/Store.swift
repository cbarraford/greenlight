import Foundation
import Observation

/// Where a workspace is: its host's id there, and its own.
struct Place: Hashable, Sendable { let host: URL, id: String }

/// Words put in Chief's field for you to finish.
struct ChiefDraft: Equatable { let host: URL, text: String }

/// What you've begun to tell a workspace's agent. The store keeps it, so it outlives the screen.
struct Draft {
    var words = ""
    var about: String?    // the question on screen when the words were begun: they answer that one, not a later one
    var note: String?     // why the last message didn't go, or that it did
    var going: Message?   // on its way
    var unsure: Message?  // sent, with no word back: the same again keeps its id
    var mayHaveArrived = false  // true only when `unsure` failed with uncertain delivery (never for .refused or .unpaired)

    /// Records a failed send and whether delivery is uncertain (reachable-error / 5xx) vs explicitly rejected (.refused / .unpaired).
    mutating func recordFailure(_ message: Message, error: Trouble, hostName: String) {
        unsure = message
        switch error {
        case .unreachable, .notRunning:
            mayHaveArrived = true
            note = "Couldn't reach \(hostName), so this may not have arrived. Send it again: it's typed once."
        case .unpaired:
            mayHaveArrived = false
            note = "\(hostName) no longer knows this iPhone. Pair it again."
        case .refused(let why):
            mayHaveArrived = false
            note = why
        }
    }

    mutating func clearUnsure(clearNote: Bool = false) {
        unsure = nil
        mayHaveArrived = false
        if clearNote { note = nil }
    }

    /// Promotes an uncertain choice reply once a live refresh observes that the agent moved past that prompt.
    mutating func resolveIfPromptMoved(askSeen: String?) {
        guard mayHaveArrived, let u = unsure, u.key != nil, askSeen != u.seen else { return }
        clearUnsure()
        note = "It isn't asking that any more, so your answer probably arrived."
    }
}

/// Everything the screens show: each paired host, its open questions, and the answers on their way.
@Observable @MainActor final class Store {
    struct HostState: Identifiable {
        let host: Host
        var questions: [Question] = []
        var questionProjects: [ProjectGroup]?
        var questionProjectsUpdated: Date?
        var removedQuestionRepos: [String: Set<String>] = [:]
        var etag: String?
        var updated: Date?      // when the questions were last known to be right
        var trouble: Trouble?
        var fresh = false       // its list is from now: until it has answered since the app was opened, this is what it said last time
        var loftPage = Paged<LoftPage>()
        var runwayPage = Paged<RunwayPage>()
        var boardPage = Paged<BoardPage>()
        var loft: LoftPage? { loftPage.page }
        var runway: RunwayPage? { runwayPage.page }
        var round = 0           // goes up on settle, revocation or an answer that waits, so a list asked for before it is dropped
        var fetchSeq = 0        // goes up on each refresh start, so an older GET finishing last is dropped
        var id: URL { host.id }
        /// When all that the Loft shows of it was last known to be right.
        var since: Date? { [updated, loftPage.updated].compactMap(\.self).min() }
        /// When all that Runway shows of it (including goals that inform its heading) was last known to be right.
        var runwaySince: Date? { [updated, runwayPage.updated, loftPage.updated].compactMap(\.self).min() }

        var hasFreshBoardProjects: Bool {
            (!loftPage.failed && loftPage.fresh && loftPage.page?.projects != nil)
                || (!runwayPage.failed && runwayPage.fresh && runwayPage.page?.projects != nil)
                || (!boardPage.failed && boardPage.fresh && boardPage.page?.projects != nil)
        }

        private var bestLiveBoard: (Date, [ProjectGroup])? {
            var liveBoards: [(Date, [ProjectGroup])] = []
            if !loftPage.failed, let p = loftPage.page?.projects { liveBoards.append((loftPage.updated ?? .distantPast, p)) }
            if !runwayPage.failed, let p = runwayPage.page?.projects { liveBoards.append((runwayPage.updated ?? .distantPast, p)) }
            if !boardPage.failed, let p = boardPage.page?.projects { liveBoards.append((boardPage.updated ?? .distantPast, p)) }
            return liveBoards.max(by: { $0.0 < $1.0 })
        }

        func questionsDiffersFromBoard(_ gp: [ProjectGroup]) -> Bool {
            guard let board = bestLiveBoard?.1 else { return true }
            let byID = Dictionary(board.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
            for g in gp {
                guard let match = byID[g.id], match.name.lowercased() == g.name.lowercased() else { return true }
                let boardRepos = Set(match.repos.map { $0.lowercased() })
                if g.repos.contains(where: { !boardRepos.contains($0.lowercased()) }) { return true }
            }
            return false
        }

        private struct QuestionProjectsMeta: Codable {
            var updated: Date
            var removed: [String: [String]]
        }

        mutating func clearRemovedIfBoardCurrent() -> Bool {
            guard let board = bestLiveBoard,
                  let qpAt = questionProjectsUpdated,
                  qpAt > .distantPast,
                  board.0 >= qpAt else { return false }
            removedQuestionRepos = [:]
            questionProjectsUpdated = .distantPast
            return true
        }

        /// Desktop Project groups this host most recently reported, or `nil` for a legacy host that never sends `projects`.
        /// Snapshot-enriched board pages win over unchanged `/v1/questions` polls so dir-derived/checked-in/forge aliases never flap;
        /// when `/v1/questions` changes more recently (rename/delete/edit), its groups take effect immediately while retaining
        /// non-removed, non-reassigned board enrichment aliases (including directory-only Projects).
        var projectGroups: [ProjectGroup]? {
            let bestBoard = bestLiveBoard
            if let qp = questionProjects {
                guard let board = bestBoard else { return qp }
                let qpAt = questionProjectsUpdated ?? .distantPast
                if qpAt <= board.0 { return board.1 }
                let boardByID = Dictionary(board.1.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
                let boardByName = Dictionary(board.1.map { ($0.name.lowercased(), $0) }, uniquingKeysWith: { first, _ in first })
                var repoOwners: [String: Int] = [:]
                for p in qp {
                    for r in Set(p.repos.map { $0.lowercased() }) { repoOwners[r, default: 0] += 1 }
                }
                return qp.map { g in
                    guard let match = boardByID[g.id] ?? boardByName[g.name.lowercased()] else { return g }
                    let removed = removedQuestionRepos[g.id]
                    var seen = Set(g.repos.map { $0.lowercased() })
                    var repos = g.repos
                    for r in match.repos {
                        let rLow = r.lowercased()
                        if seen.contains(rLow) { continue }
                        let bare = rLow.split(separator: "/").last.map(String.init) ?? rLow
                        if (repoOwners[rLow] ?? 0) > 0 || (!seen.contains(bare) && (repoOwners[bare] ?? 0) > 0) { continue }
                        if let removed, removed.contains(rLow) || removed.contains(bare) { continue }
                        seen.insert(rLow)
                        repos.append(r)
                    }
                    return ProjectGroup(id: g.id, name: g.name, repos: repos)
                }
            }
            if let board = bestBoard { return board.1 }
            let stale: [(Date, [ProjectGroup])] = [
                loftPage.page?.projects.map { (loftPage.updated ?? .distantPast, $0) },
                runwayPage.page?.projects.map { (runwayPage.updated ?? .distantPast, $0) },
                boardPage.page?.projects.map { (boardPage.updated ?? .distantPast, $0) },
            ].compactMap(\.self)
            return stale.max(by: { $0.0 < $1.0 })?.1
        }

        /// As this phone last knew it.
        init(host: Host, known: Known) {
            self.host = host
            known.prune(host)
            if let was = known.last([Question].self, "questions", host) { (questions, updated) = was }
            if let was = known.last([ProjectGroup].self, "qprojects", host) { (questionProjects, questionProjectsUpdated) = (was.page, was.at) }
            if let was = known.last(QuestionProjectsMeta.self, "qprojects_meta", host) {
                questionProjectsUpdated = was.page.updated
                removedQuestionRepos = was.page.removed.mapValues { Set($0) }
            }
            if let was = known.last(LoftPage.self, "loft", host) { loftPage = Paged(page: was.page, updated: was.at) }
            if let was = known.last(RunwayPage.self, "runway", host) { runwayPage = Paged(page: was.page, updated: was.at) }
            if let was = known.last(BoardPage.self, "board", host) { boardPage = Paged(page: was.page, updated: was.at) }
        }

        func persistQuestionProjectsMeta(to known: Known) {
            let at = questionProjectsUpdated ?? .distantPast
            known.keep(QuestionProjectsMeta(updated: at, removed: removedQuestionRepos.mapValues { $0.sorted() }), "qprojects_meta", host, at: at)
        }
    }

    /// A page as the host last sent it, and when it last said so. `failed`: the host answers, but not with this. `fresh`: answered since foregrounding. `seq` goes up on each fetch, so an older one ending last is dropped.
    struct Paged<T> { var page: T?, etag: String?, failed = false, updated: Date?, fresh = false, seq = 0 }

    /// A change Chief is driving, and the host it's on.
    struct RunwayItem: Identifiable, Hashable {
        let host: Host, track: RunwayPage.Track
        var id: String { track.ref.isEmpty && track.pr == nil ? "\(host.id.absoluteString)#\(track.id)" : track.id }
    }

    /// A workspace and the host it's on.
    struct Spot: Identifiable, Hashable {
        let host: Host, space: Space
        var place: Place { Place(host: host.id, id: space.id) }
        var id: Place { place }
    }

    /// A question and the host asking it: ids repeat across hosts.
    struct Asked: Identifiable, Hashable {
        let host: Host, q: Question
        var id: String { Asked.id(host, q.id) }
        static func id(_ host: Host, _ question: String) -> String { host.url.absoluteString + "#" + question }
    }

    /// One settled-answer banner, with its own id so repeated identical labels re-announce and reset the timer.
    struct Notice: Equatable, Identifiable {
        let id = UUID()
        let words: String
        var dropped = false  // says why an answer wasn't sent: what comes next is added to it
    }

    struct InFlight: Equatable {
        let host: Host
        let text: String
    }

    private static let changedLoadedNote = "The question changed, so your answer wasn't sent. This is what it asks now."

    private(set) var hosts: [HostState] = []
    private(set) var vaultError: Vault.LoadError?
    private(set) var sending: [String: InFlight] = [:]  // Asked.id → host + answer on its way
    private(set) var notes: [String: String] = [:]      // Asked.id → why its answer wasn't recorded
    private(set) var staleSeen: [String: String] = [:]  // Asked.id → q.seen known to be outdated
    private(set) var unpairing: Set<Host> = []          // hosts with an unpair call in flight
    private(set) var pairing = false                    // a pair call is in flight
    private(set) var hostNotices: [Host: String] = [:]  // Host (incl. token) → unresolved host-management notice
    /// Where a `greenlight://` widget link asks the app to open.
    enum Route: Equatable { case loft, answer(String) }

    var done: Notice?                                   // the last answer's result, shown for a few seconds
    var opened: String?                                 // the Asked.id of a notification that was tapped
    var route: Route?                                   // the screen a greenlight:// link asked to show
    var floor = Floor.loft
    var draft: ChiefDraft?                              // for the Chief tab to pick up
    var muted = false                                   // notifications are turned off for Greenlight in Settings
    var drafts: [Place: Draft] = [:]
    private(set) var selectedProjects: Set<String> = [] {
        didSet {
            if selectedProjects != oldValue {
                let active = Set(selectedProjects.map { $0.lowercased() })
                legacyRawProjects = legacyRawProjects.filter { active.contains($0.lowercased()) }
                known.saveProjectSelection(Known.ProjectSelection(selected: selectedProjects.sorted(), legacy: legacyRawProjects.sorted()))
            }
        }
    }
    private(set) var legacyRawProjects: Set<String> = []
    private(set) var held: [Held] = [] { didSet { known.hold(held, was: oldValue) } }  // answers waiting for their host
    private(set) var away: Away?                        // as the hosts keep them, or an edit on its way there; nil until one has said
    private(set) var awayUnsaved = false                // `away` is an edit no host has taken yet: `follow` tries again
    private var awayWork: Task<Void, Never>?            // the last save or sync of `away`: the next waits for it
    private let vault: any HostVault
    let known: Known
    let every: Duration  // between refreshes
    @ObservationIgnored var watched: () -> Bool = { true }  // whether anyone can see what the app says now

    init(vault: any HostVault = Vault(), known: Known = Known(), every: Duration = .seconds(4)) {
        (self.vault, self.known, self.every) = (vault, known, every)
        reloadVault()
    }

    @discardableResult func reloadVault() -> Bool {
        switch vault.load() {
        case .success(let loaded):
            vaultError = nil
            if hosts.isEmpty {  // locked until the first unlock too
                hosts = loaded.map { HostState(host: $0, known: known) }
                let waiting = known.held
                if !waiting.isEmpty { held = waiting }
                let loadedSelection = known.loadProjectSelection()
                let saved = loadedSelection.selected.compactMap(Self.cleanProject)
                if !saved.isEmpty {
                    legacyRawProjects = Set(loadedSelection.legacy.compactMap(Self.cleanProject))
                    selectedProjects = Set(saved)
                }
            }
            return true
        case .failure(let err):
            vaultError = err
            return false
        }
    }

    /// Explicitly deletes the stored Keychain item (after user confirmation) to recover from a corrupt vault. What its hosts said goes too.
    @discardableResult func resetVault() -> Bool {
        guard vaultError == .corrupt, vault.clear() else { return false }
        vaultError = nil
        (hosts, held, selectedProjects) = ([], [], [])
        known.forgetAll()
        hostNotices = [:]
        pruneQuestionState()
        return true
    }

    func dismissHostNotice(_ host: Host) { hostNotices[host] = nil }

    /// Every open question you haven't answered as it stands, the longest-waiting first.
    var asked: [Asked] {
        let answered = Dictionary(held.map { ($0.id, $0.q.seen) }) { $1 }
        return hosts.flatMap { h in h.questions.map { Asked(host: h.host, q: $0) } }.filter { answered[$0.id] != $0.q.seen }.sorted { $0.q.asked < $1.q.asked }
    }
    var loading: Bool { hosts.contains { !$0.fresh && $0.trouble == nil } }
    /// A host this phone knows nothing of yet.
    var unheard: Bool { hosts.contains { $0.updated == nil && $0.trouble == nil } }
    /// The hosts that answered last time, by this phone's id there.
    var reached: [String] { hosts.filter { $0.fresh && $0.trouble == nil }.map(\.host.device) }
    /// What the notifications, the badge and the widget go by. An answer that starts or stops waiting moves from one list to the other.
    var shown: [[String]] { [asked.map(\.id), held.map(\.id), hosts.map(\.host.device), reached, count.map { ["\($0)"] } ?? []] }
    /// How many answers are needed, or nil while a host that was never reached, or hasn't answered since the app was opened, could have more, or the
    /// pairings can't be read. So `shown` changes when a corrupt vault is reset, though it has no hosts before or after.
    var count: Int? { vaultError == nil && !loading && hosts.allSatisfy { $0.updated != nil || $0.trouble == .unpaired } ? asked.count : nil }
    /// Still paired, and not known to have revoked this phone: a late reply from any other host is dropped.
    func paired(_ h: Host) -> Bool { hosts.contains { $0.host == h && $0.trouble != .unpaired } }
    /// Stores a page a screen asked for itself.
    func keep(_ page: (some Encodable)?, _ name: String, _ h: Host) { if paired(h) { known.keep(page, name, h) } }
    func isStale(_ a: Asked) -> Bool { staleSeen[a.id] == a.q.seen }
    func hostState(forAskedID id: String) -> HostState? { hosts.first { id.hasPrefix(Asked.id($0.host, "")) } }

    /// No host can be reached.
    var offline: Bool { !hosts.isEmpty && hosts.allSatisfy { $0.trouble == .unreachable || $0.trouble == .notRunning } }

    /// How old the oldest part of the Loft is, when that isn't simply now.
    var asOf: Date? { oldest(hosts.map(\.since)) }
    /// How old the oldest part of Runway is, when that isn't simply now.
    var runwayAsOf: Date? { oldest(hosts.map(\.runwaySince)) }
    func oldest(_ dates: [Date?]) -> Date? {
        dates.compactMap(\.self).min().flatMap { offline || isOld($0) ? $0 : nil }
    }

    // ---- project filter (shared across Loft, Runway and Center; Chief, notifications and widgets stay unfiltered)

    nonisolated static func cleanProject(_ raw: String?) -> String? {
        guard let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return nil }
        return s
    }

    var isProjectFiltered: Bool { !selectedProjects.isEmpty }

    func isProjectSelected(_ project: String) -> Bool {
        guard let name = Self.cleanProject(project) else { return false }
        return selectedProjectKeys.contains(name.lowercased())
    }

    func toggleProject(_ project: String) {
        guard let name = Self.cleanProject(project) else { return }
        let key = name.lowercased()
        let existing = selectedProjects.filter { $0.lowercased() == key }
        if !existing.isEmpty {
            selectedProjects.subtract(existing)
        } else {
            selectedProjects.insert(name)
        }
    }

    func clearProjectFilter() { selectedProjects = [] }

    /// Maps raw repository/project names to desktop Project display names, preferring each host's own mapping and online hosts over offline caches.
    @MainActor struct ProjectResolver {
        private struct Table {
            let exactRepo: [String: String]
            let bareRepo: [String: String]
            let groupName: [String: String]

            init(_ groups: [ProjectGroup]) {
                var exact: [String: String] = [:], bare: [String: String] = [:], names: [String: String] = [:]
                for g in groups {
                    let name = g.name
                    let nKey = name.lowercased()
                    if names[nKey] == nil { names[nKey] = name }
                    for r in g.repos {
                        let rKey = r.lowercased()
                        if exact[rKey] == nil { exact[rKey] = name }
                        if !rKey.contains("/"), bare[rKey] == nil { bare[rKey] = name }
                    }
                }
                (exactRepo, bareRepo, groupName) = (exact, bare, names)
            }

            func lookup(_ low: String) -> String? {
                if let hit = exactRepo[low] { return hit }
                if let slash = low.lastIndex(of: "/") {
                    let tail = String(low[low.index(after: slash)...])
                    if let hit = bareRepo[tail] { return hit }
                }
                return groupName[low]
            }
        }

        private let merged: Table
        private let byHost: [URL: Table]

        init(mergedGroups: [ProjectGroup], hostGroups: [(URL, [ProjectGroup])]) {
            self.merged = Table(mergedGroups)
            self.byHost = Dictionary(uniqueKeysWithValues: hostGroups.map { ($0.0, Table($0.1)) })
        }

        func canonicalGroupName(_ name: String) -> String? {
            guard let clean = Store.cleanProject(name) else { return nil }
            return merged.groupName[clean.lowercased()] ?? clean
        }

        func resolve(_ raw: String?, on host: URL? = nil) -> String? {
            guard let s = Store.cleanProject(raw) else { return nil }
            let low = s.lowercased()
            if let host, let hostTable = byHost[host] {
                if let hit = hostTable.lookup(low) {
                    return merged.groupName[hit.lowercased()] ?? hit
                }
                return s
            }
            return merged.lookup(low) ?? s
        }

        func searchTerms(for rawProjects: [String?], on host: URL? = nil) -> [String] {
            var seen = Set<String>()
            var out: [String] = []
            for raw in rawProjects {
                guard let clean = Store.cleanProject(raw) else { continue }
                if seen.insert(clean.lowercased()).inserted { out.append(clean) }
                if let resolved = resolve(clean, on: host), seen.insert(resolved.lowercased()).inserted { out.append(resolved) }
            }
            return out
        }

        func searchTerms(for copies: [(host: URL, project: String?)]) -> [String] {
            var seen = Set<String>()
            var out: [String] = []
            for copy in copies {
                guard let clean = Store.cleanProject(copy.project) else { continue }
                if seen.insert(clean.lowercased()).inserted { out.append(clean) }
                if let resolved = resolve(clean, on: copy.host), seen.insert(resolved.lowercased()).inserted { out.append(resolved) }
            }
            return out
        }
    }

    /// Hosts ordered with reachable/online hosts before offline caches so stale offline mappings never override live ones.
    private var hostsByFreshness: [HostState] {
        hosts.filter { $0.trouble == nil } + hosts.filter { $0.trouble != nil }
    }

    private static func cleanedGroups(_ raw: [ProjectGroup]) -> [ProjectGroup] {
        raw.compactMap { g -> ProjectGroup? in
            guard let name = cleanProject(g.name) else { return nil }
            return ProjectGroup(id: g.id, name: name, repos: g.repos.compactMap(cleanProject))
        }
    }

    private static func mergeGroups(_ lists: [[ProjectGroup]]) -> [ProjectGroup] {
        var out: [ProjectGroup] = []
        var indexByName: [String: Int] = [:]
        for groups in lists {
            for g in groups {
                let key = g.name.lowercased()
                if let idx = indexByName[key] {
                    var seen = Set(out[idx].repos.map { $0.lowercased() })
                    var merged = out[idx].repos
                    for r in g.repos where seen.insert(r.lowercased()).inserted { merged.append(r) }
                    out[idx] = ProjectGroup(id: out[idx].id, name: out[idx].name, repos: merged)
                } else {
                    indexByName[key] = out.count
                    out.append(g)
                }
            }
        }
        return out
    }

    /// Desktop Project groups merged across all paired hosts by case-insensitive display name (online hosts first).
    var projectGroups: [ProjectGroup] {
        Self.mergeGroups(hostsByFreshness.compactMap { $0.projectGroups.map(Self.cleanedGroups) })
    }

    func makeProjectResolver() -> ProjectResolver {
        let perHost: [(URL, [ProjectGroup])] = hostsByFreshness.compactMap { h in
            guard let groups = h.projectGroups else { return nil }
            return (h.id, Self.cleanedGroups(groups))
        }
        return ProjectResolver(mergedGroups: Self.mergeGroups(perHost.map(\.1)), hostGroups: perHost)
    }

    /// Distinct search terms covering both raw repo names and their resolved desktop Project names.
    func projectSearchTerms(for rawProjects: [String?], on host: URL? = nil) -> [String] {
        makeProjectResolver().searchTerms(for: rawProjects, on: host)
    }

    /// Every project one host named (desktop Project groups plus resolved/unassigned item repos).
    private func projects(of h: HostState, resolver: ProjectResolver) -> Set<String> {
        var found: Set<String> = []
        func add(_ raw: String?) { if let name = resolver.resolve(raw, on: h.id) { found.insert(name) } }
        for g in h.projectGroups ?? [] { if let name = resolver.canonicalGroupName(g.name) { found.insert(name) } }
        for q in h.questions { for p in q.allProjects { add(p) } }
        for g in h.loft?.goals ?? [] { for p in g.allProjects { add(p) } }
        for s in h.loft?.shipped ?? [] { add(s.project) }
        for d in h.loft?.decided ?? [] { add(d.project) }
        for t in h.runway?.tracks ?? [] { add(t.project) }
        for m in h.runway?.merged ?? [] { add(m.project) }
        for w in h.boardPage.page?.workspaces ?? [] { add(w.project) }
        for item in held where item.host == h.id { for p in item.q.allProjects { add(p) } }
        return found
    }

    /// Every project the paired hosts name (desktop Project groups, plus any unassigned repositories).
    var availableProjects: [String] {
        let resolver = makeProjectResolver()
        return hosts.reduce(into: Set<String>()) { $0.formUnion(projects(of: $1, resolver: resolver)) }
            .sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    /// Projects listed in the picker: all known projects plus any remembered selection (case-insensitively deduped) so it can always be unticked.
    var pickerProjects: [String] {
        let available = availableProjects
        var seen = Set(available.map { $0.lowercased() })
        var out = available
        for s in selectedProjects where seen.insert(s.lowercased()).inserted { out.append(s) }
        return out.sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    var showProjectPicker: Bool { !hosts.isEmpty && (availableProjects.count > 1 || isProjectFiltered) }

    var projectFilterLabel: String {
        if selectedProjects.isEmpty { return "All projects" }
        if selectedProjects.count == 1, let only = selectedProjects.first { return only }
        return "\(selectedProjects.count) projects"
    }

    /// The heading of a page with nothing waiting. It speaks only for the projects shown.
    var nothingNeedsYou: String { isProjectFiltered ? "Nothing needs you in \(projectFilterLabel)" : "Nothing needs you" }

    var projectFilterSummary: String {
        if selectedProjects.isEmpty { return "All projects" }
        return selectedProjects.sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }.joined(separator: ", ")
    }

    private var selectedProjectKeys: Set<String> { Set(selectedProjects.map { $0.lowercased() }) }

    private func availableProjectKeys(using resolver: ProjectResolver) -> Set<String> {
        hosts.reduce(into: Set<String>()) { acc, h in
            for name in projects(of: h, resolver: resolver) { acc.insert(name.lowercased()) }
        }
    }

    /// Pre-upgrade saved raw repo selections that do not name any currently available project.
    func legacyRawKeys(using resolver: ProjectResolver) -> Set<String> {
        guard !legacyRawProjects.isEmpty else { return [] }
        return Set(legacyRawProjects.map { $0.lowercased() }).subtracting(availableProjectKeys(using: resolver))
    }

    private func matchesRaw(_ raw: String?, on host: URL? = nil, resolver: ProjectResolver, keys: Set<String>, legacyKeys: Set<String>) -> Bool {
        guard isProjectFiltered, let clean = Self.cleanProject(raw) else { return true }
        if let resolved = resolver.resolve(clean, on: host), keys.contains(resolved.lowercased()) { return true }
        return legacyKeys.contains(clean.lowercased())  // keeps a pre-upgrade saved repo selection working until unticked
    }

    private func matchesRawList(_ projects: [String], on host: URL? = nil, resolver: ProjectResolver, keys: Set<String>, legacyKeys: Set<String>) -> Bool {
        guard isProjectFiltered, !projects.isEmpty else { return true }
        return projects.contains { matchesRaw($0, on: host, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
    }

    private func belongs(_ raw: String?, on host: URL? = nil, to projectKey: String, resolver: ProjectResolver, isLegacy: Bool) -> Bool {
        guard let clean = Self.cleanProject(raw) else { return false }
        if resolver.resolve(clean, on: host)?.lowercased() == projectKey { return true }
        return isLegacy && clean.lowercased() == projectKey
    }

    /// Items carrying no project (e.g. from an older host, or host-wide questions) stay visible while filtered.
    func matchesProject(_ raw: String?) -> Bool {
        let resolver = makeProjectResolver()
        return matchesRaw(raw, resolver: resolver, keys: selectedProjectKeys, legacyKeys: legacyRawKeys(using: resolver))
    }

    func matchesProjects(_ projects: [String]) -> Bool {
        let resolver = makeProjectResolver()
        return matchesRawList(projects, resolver: resolver, keys: selectedProjectKeys, legacyKeys: legacyRawKeys(using: resolver))
    }

    var filteredAsked: [Asked] {
        guard isProjectFiltered else { return asked }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return asked.filter { matchesRawList($0.q.allProjects, on: $0.host.id, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
    }
    /// The questions "Later" goes through from this one. One the filter hides (opened from a notification) is among them all, and so are those after it.
    func queue(for id: String, everyProject: Bool = false) -> (asked: [Asked], every: Bool) {
        if everyProject { return (asked, true) }
        let shown = filteredAsked
        return shown.contains { $0.id == id } ? (shown, false) : (asked, true)
    }
    var hiddenAskedCount: Int { asked.count - filteredAsked.count }
    func askedCount(in project: String) -> Int {
        let resolver = makeProjectResolver(), key = project.lowercased(), isLegacy = legacyRawKeys(using: resolver).contains(key)
        return asked.count { a in a.q.allProjects.contains { belongs($0, on: a.host.id, to: key, resolver: resolver, isLegacy: isLegacy) } }
    }
    func projectNote(for project: String, resolver precomputed: ProjectResolver? = nil, legacyKeys precomputedLegacy: Set<String>? = nil) -> (text: String, urgent: Bool) {
        let resolver = precomputed ?? makeProjectResolver(), key = project.lowercased()
        let isLegacy = (precomputedLegacy ?? legacyRawKeys(using: resolver)).contains(key)
        let q = asked.count { a in a.q.allProjects.contains { belongs($0, on: a.host.id, to: key, resolver: resolver, isLegacy: isLegacy) } }
        if q > 0 { return (q == 1 ? "1 answer needed" : "\(q) answers needed", true) }
        let g = goalsWithCopies.count { entry in
            entry.copies.contains { c in c.goal.allProjects.contains { belongs($0, on: c.host.id, to: key, resolver: resolver, isLegacy: isLegacy) } }
        }
        if g > 0 { return (g == 1 ? "1 goal" : "\(g) goals", false) }
        let w = spots.count { belongs($0.space.project, on: $0.host.id, to: key, resolver: resolver, isLegacy: isLegacy) }
        if w > 0 { return (w == 1 ? "1 workspace" : "\(w) workspaces", false) }
        return ("No active items", false)
    }
    var filteredGoals: [Goal] {
        guard isProjectFiltered else { return goals }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return goalsWithCopies.compactMap { entry in
            if entry.goal.allProjects.isEmpty { return entry.goal }
            let hit = entry.copies.contains { c in
                c.goal.allProjects.contains { matchesRaw($0, on: c.host.id, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
            }
            return hit ? entry.goal : nil
        }
    }
    private func matchesAnyCopy(_ copies: [(host: URL, project: String?)], resolver: ProjectResolver, keys: Set<String>, legacyKeys: Set<String>) -> Bool {
        guard copies.contains(where: { Self.cleanProject($0.project) != nil }) else { return true }
        return copies.contains { Self.cleanProject($0.project) != nil && matchesRaw($0.project, on: $0.host, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
    }
    var filteredShipped: [LoftPage.Shipped] {
        guard isProjectFiltered else { return shipped }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return shippedWithCopies.compactMap { matchesAnyCopy($0.copies, resolver: resolver, keys: keys, legacyKeys: legacyKeys) ? $0.item : nil }
    }
    var filteredDecided: [Decided] {
        guard isProjectFiltered else { return decided }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return decidedWithCopies.compactMap { entry in
            guard entry.copies.contains(where: { Self.cleanProject($0.what.project) != nil }) else { return entry.item }
            if Self.cleanProject(entry.item.what.project) != nil,
               matchesRaw(entry.item.what.project, on: entry.item.host, resolver: resolver, keys: keys, legacyKeys: legacyKeys) {
                return entry.item
            }
            return entry.copies.first { Self.cleanProject($0.what.project) != nil && matchesRaw($0.what.project, on: $0.host, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
        }
    }
    var filteredRunwayTracks: [RunwayItem] {
        guard isProjectFiltered else { return runwayTracks }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return runwayTracks.filter { matchesRaw($0.track.project, on: $0.host.id, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
    }
    var filteredRunwayMerged: [RunwayPage.Merged] {
        guard isProjectFiltered else { return runwayMerged }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return runwayMergedWithCopies.compactMap { matchesAnyCopy($0.copies, resolver: resolver, keys: keys, legacyKeys: legacyKeys) ? $0.item : nil }
    }
    /// Per-host raw project copies for each merged Runway item, so search resolves project names with exact host provenance.
    var runwayMergedCopies: [String: [(host: URL, project: String?)]] {
        Dictionary(uniqueKeysWithValues: runwayMergedWithCopies.map { ($0.item.id, $0.copies) })
    }
    var filteredSpots: [Spot] {
        guard isProjectFiltered else { return spots }
        let resolver = makeProjectResolver(), keys = selectedProjectKeys, legacyKeys = legacyRawKeys(using: resolver)
        return spots.filter { matchesRaw($0.space.project, on: $0.host.id, resolver: resolver, keys: keys, legacyKeys: legacyKeys) }
    }

    // ---- the Loft, across hosts

    /// Nothing to show yet, and a host still to answer. The goals of one that has aren't kept back for the others.
    var loadingGoals: Bool { awaitingGoals && filteredGoals.isEmpty }
    /// Every host's goals are here: only then does an empty list say there are none.
    var knowsGoals: Bool { hosts.allSatisfy { $0.loft != nil && !$0.loftPage.failed && $0.trouble == nil } }
    /// A host's goals are still to come.
    var awaitingGoals: Bool { hosts.contains { $0.loft == nil && !$0.loftPage.failed && $0.trouble == nil } }

    /// Which of two copies of one PR stands for it, the lowest first: one that needs you, else Chief's, else the more urgent. As phone_loft._stand has it on one host.
    private static func stand(_ kind: Goal.Kind, _ driven: Bool) -> (Int, Int, Int) { (kind == .needs ? 0 : 1, driven ? 0 : 1, kind.rank) }

    private static func parts(_ copies: [Goal]) -> [Goal.Part] {
        Dictionary(grouping: copies.flatMap { $0.parts ?? [] }, by: \.id).values
            .compactMap { group in
                guard var best = group.min(by: { stand($0.kind, $0.driven ?? false) < stand($1.kind, $1.driven ?? false) }) else { return nil }
                if cleanProject(best.project) == nil { best.project = group.compactMap { cleanProject($0.project) }.first }
                return best
            }
            .sorted { ($0.kind.rank, $0.id) < ($1.kind.rank, $1.id) }
    }

    /// One goal as every host has it. Copies with the same id or a part in common are one: a PR stacked on another may be open on only one host.
    private struct Joined { var keys: Set<String>, copies: [(host: Host, goal: Goal)] }
    private var joined: [Joined] {
        var out: [Joined] = []
        for h in hosts {
            for g in h.loft?.goals ?? [] {
                var one = Joined(keys: Set([g.id] + (g.parts ?? []).map(\.id)), copies: [])
                let met = out.filter { !$0.keys.isDisjoint(with: one.keys) }
                out.removeAll { !$0.keys.isDisjoint(with: one.keys) }
                one.keys = met.reduce(one.keys) { $0.union($1.keys) }
                one.copies = met.flatMap(\.copies) + [(h.host, g)]
                out.append(one)
            }
        }
        return out
    }

    private static func goal(_ copies: [Goal]) -> Goal? {
        // a host with only the end of a stack names it by a PR that another host has under the one leading it
        let leads = copies.filter { c in !copies.contains { o in o.id != c.id && o.parts?.contains { $0.id == c.id } == true } }
        guard var g = copies.min(by: { stand($0.kind, $0.driven > 0) < stand($1.kind, $1.driven > 0) }),
              let name = (leads.isEmpty ? copies : leads).min(by: { $0.id < $1.id }) else { return nil }
        (g.id, g.title) = (name.id, name.title)  // the same whichever copy is urgent
        let parts = parts(copies), told = copies.map(\.progress).filter { $0.unit == "parts" }
        if let first = parts.first, copies.allSatisfy({ $0.parts?.isEmpty == false }) { (g.kind, g.say) = (first.kind, first.say) }  // so it never disagrees with its page
        guard g.kind != .done else { return nil }  // each host knew of a part that another saw merge
        let of = max(parts.count, told.map(\.of).max() ?? 0)
        // a merged part with a question still open is `needs` here, and done in its host's own count
        if of > 1 { g.progress = .init(done: max(parts.count { $0.kind == .done }, told.map(\.done).max() ?? 0), of: of, unit: "parts") }
        (g.driven, g.moved) = (copies.map(\.driven).max() ?? 0, copies.map(\.moved).max() ?? 0)
        if cleanProject(g.project) == nil {
            g.project = copies.compactMap { cleanProject($0.project) }.first ?? parts.compactMap { cleanProject($0.project) }.first
        }
        return g
    }

    private var goalsWithCopies: [(goal: Goal, copies: [(host: Host, goal: Goal)])] {
        joined.compactMap { j in Self.goal(j.copies.map(\.goal)).map { ($0, j.copies) } }
            .sorted { ($0.goal.kind.rank, -$0.goal.moved, $0.goal.id) < ($1.goal.kind.rank, -$1.goal.moved, $1.goal.id) }
    }

    var goals: [Goal] { goalsWithCopies.map(\.goal) }

    private func copies(_ goal: String) -> [(host: Host, goal: Goal)] { joined.first { $0.copies.contains { $0.goal.id == goal } }?.copies ?? [] }

    /// A goal's workspaces on every host that has it, the most urgent first.
    func parts(_ goal: String) -> [Goal.Part] { Self.parts(copies(goal).map(\.goal)) }

    /// Where those are, every host's copy.
    func places(_ goal: String) -> Set<Place> {
        Set(copies(goal).flatMap { c in (c.goal.parts ?? []).compactMap { $0.workspace.map { Place(host: c.host.id, id: $0) } } })
    }

    /// The goal a page was opened for. Its id changes when its PR opens, say: then it's the one with a workspace this one `had`.
    func goal(_ id: String, had: Set<Place>) -> Goal? {
        let same = copies(id)
        return same.isEmpty ? goals.first { !places($0.id).isDisjoint(with: had) } : Self.goal(same.map(\.goal))
    }

    private static func waits(_ copies: [(host: Host, goal: Goal)], on a: Asked) -> Bool { copies.contains { $0.host == a.host && $0.goal.asks.contains(a.q.id) } }

    /// The open questions a goal waits on, on any host.
    func asked(about goal: String) -> [Asked] {
        let copies = copies(goal)
        return asked.filter { Self.waits(copies, on: $0) }
    }

    /// The workspace a part's row opens, on the host this copy of it came from.
    func place(_ p: Goal.Part, of goal: String) -> Place? {
        guard let id = p.workspace, let c = copies(goal).first(where: { $0.goal.parts?.contains { $0.isCopy(p) } == true }) else { return nil }
        return Place(host: c.host.id, id: id)
    }

    private var shippedWithCopies: [(item: LoftPage.Shipped, copies: [(host: URL, project: String?)])] {
        var byID: [String: (item: LoftPage.Shipped, copies: [(host: URL, project: String?)])] = [:]
        for h in hosts {
            for s in h.loft?.shipped ?? [] {
                if let prev = byID[s.id] {
                    let newer = s.at >= prev.item.at ? s : prev.item
                    let older = s.at >= prev.item.at ? prev.item : s
                    var merged = newer
                    if Self.cleanProject(merged.project) == nil { merged.project = Self.cleanProject(older.project) }
                    byID[s.id] = (merged, prev.copies + [(h.id, s.project)])
                } else {
                    byID[s.id] = (s, [(h.id, s.project)])
                }
            }
        }
        return byID.values.sorted { ($0.item.at, $1.item.id) > ($1.item.at, $0.item.id) }
    }

    var shipped: [LoftPage.Shipped] { shippedWithCopies.map(\.item) }

    /// What Chief decided, and the host it did that on.
    struct Decided: Identifiable, Hashable {
        let host: URL, what: LoftPage.Decided
        var id: Self { self }
    }
    private var decidedWithCopies: [(item: Decided, copies: [Decided])] {
        struct Key: Hashable { let what, why, goal, workspace: String; let at: Double }
        var byKey: [Key: (item: Decided, copies: [Decided])] = [:]  // the same one from two hosts (even one older without project), or twice from one, is one row
        for h in hosts {
            for d in h.loft?.decided ?? [] {
                let item = Decided(host: h.id, what: d)
                let key = Key(what: d.what, why: d.why, goal: d.goal, workspace: d.workspace, at: d.at)
                if let prev = byKey[key] {
                    let chosen = (Self.cleanProject(prev.item.what.project) == nil && Self.cleanProject(d.project) != nil) ? item : prev.item
                    byKey[key] = (chosen, prev.copies + [item])
                } else {
                    byKey[key] = (item, [item])
                }
            }
        }
        return byKey.values.sorted { ($0.item.what.at, $0.item.what.what, $0.item.what.workspace, $0.item.what.goal, $0.item.what.why) > ($1.item.what.at, $1.item.what.what, $1.item.what.workspace, $1.item.what.goal, $1.item.what.why) }
    }
    var decided: [Decided] { decidedWithCopies.map(\.item) }

    func askChief(_ host: URL, _ text: String) { (draft, floor) = (ChiefDraft(host: host, text: text), .chief) }
    func lookAtChief(_ host: URL) { askChief(host, "") }

    /// Shows what a `greenlight://` link points to, never sending an answer. Returns the host whose questions should be refreshed, if any.
    @discardableResult func open(_ link: AppLink) -> Host? {
        if vaultError == .unavailable { reloadVault() }
        switch link {
        case .loft:
            route = .loft
            return nil
        case .question(let device, let id):
            guard let host = hosts.first(where: { $0.host.device == device })?.host else {
                route = .loft
                return nil
            }
            doubt(host.id, unlessKnown: id)
            route = .answer(Asked.id(host, id))
            return host
        }
    }

    /// The host whose Chief the Chief tab shows: the one just asked for, else the one picked there, else the first.
    func chiefHost(_ chosen: String?) -> HostState? {
        let at = draft?.host.absoluteString ?? chosen
        return hosts.first { $0.id.absoluteString == at } ?? hosts.first
    }

    /// The hosts to register with and send away hours to, by this phone's id there. None in the background, so coming back is a change.
    func reachable(active: Bool) -> [String] { active ? reached : [] }

    /// "Holds up <goal>": the goal's name on the Loft, else what the question says it's about.
    func headline(_ a: Asked) -> String {
        joined.first { Self.waits($0.copies, on: a) }.flatMap { Self.goal($0.copies.map(\.goal)) }.map { "Holds up \($0.title)" } ?? a.q.headline
    }

    // ---- Runway, across hosts

    var knowsRunway: Bool { hosts.allSatisfy { $0.runway != nil && !$0.runwayPage.failed && $0.trouble == nil } }
    var awaitingRunway: Bool { hosts.contains { $0.runway == nil && !$0.runwayPage.failed && $0.trouble == nil } }
    /// At least one host has answered `/v1/runway` since the app opened or resumed (not only cached offline data or fresh questions).
    var hasFreshRunway: Bool { hosts.contains { $0.runwayPage.fresh && !$0.runwayPage.failed && $0.trouble == nil && $0.runway != nil } }

    var runwayStages: [String] {
        hosts.compactMap(\.runway?.stages).first { $0.count == 5 } ?? ["Build", "Review", "Check", "Try it out", "Merge"]
    }

    /// Every change Chief is driving across hosts, earliest stage first then highest PR number (renderRunway in app/dashboard.html).
    /// The same PR on two hosts shows once, from the copy that needs attention most (else furthest along).
    /// A PR another host already saw merge is excluded so an offline host's cached track never shows beside its merge.
    var runwayTracks: [RunwayItem] {
        let mergedIDs = Set(hosts.flatMap { ($0.runway?.merged ?? []).map(\.id) })
        var best: [String: RunwayItem] = [:]
        for h in hosts {
            for t in h.runway?.tracks ?? [] {
                if (!t.ref.isEmpty || t.pr != nil), mergedIDs.contains(t.id) { continue }
                let item = RunwayItem(host: h.host, track: t)
                if let prev = best[item.id] {
                    let a = (t.kind.rank, -t.clampedPos, -t.at, h.host.name)
                    let b = (prev.track.kind.rank, -prev.track.clampedPos, -prev.track.at, prev.host.name)
                    var winner = a < b ? item : prev
                    let loser = a < b ? prev : item
                    if Self.cleanProject(winner.track.project) == nil, let proj = Self.cleanProject(loser.track.project) {
                        var updated = winner.track
                        updated.project = proj
                        winner = RunwayItem(host: winner.host, track: updated)
                    }
                    best[item.id] = winner
                } else {
                    best[item.id] = item
                }
            }
        }
        return best.values.sorted {
            ($0.track.clampedPos, -($0.track.pr ?? 0), -$0.track.at, -$0.track.since, $0.track.id, $0.host.name)
                < ($1.track.clampedPos, -($1.track.pr ?? 0), -$1.track.at, -$1.track.since, $1.track.id, $1.host.name)
        }
    }

    private var runwayMergedWithCopies: [(item: RunwayPage.Merged, copies: [(host: URL, project: String?)])] {
        func proofRank(_ m: RunwayPage.Merged) -> (Int, Int, Int) { (m.checked, m.part, m.proof?.count ?? 0) }
        var byID: [String: (item: RunwayPage.Merged, copies: [(host: URL, project: String?)])] = [:]
        for h in hosts {
            for m in h.runway?.merged ?? [] {
                guard let prev = byID[m.id] else { byID[m.id] = (m, [(h.id, m.project)]); continue }
                let newer = m.at >= prev.item.at ? m : prev.item
                let older = m.at >= prev.item.at ? prev.item : m
                let bestProof = proofRank(newer) >= proofRank(older) ? newer : older
                byID[m.id] = (RunwayPage.Merged(
                    id: newer.id, pr: newer.pr ?? older.pr, ref: newer.ref.isEmpty ? older.ref : newer.ref,
                    title: newer.title, at: max(m.at, prev.item.at),
                    checked: bestProof.checked, part: bestProof.part, of: bestProof.of,
                    summary: bestProof.summary, proof: bestProof.proof,
                    project: Self.cleanProject(newer.project) ?? Self.cleanProject(older.project)
                ), prev.copies + [(h.id, m.project)])
            }
        }
        return byID.values.sorted { ($0.item.at, $1.item.id) > ($1.item.at, $0.item.id) }
    }

    /// Recent merges across hosts, newest first, each PR once (carrying recorded proof across if a newer timestamp lacks it).
    var runwayMerged: [RunwayPage.Merged] { runwayMergedWithCopies.map(\.item) }

    // ---- the Center, across hosts

    var loadingBoard: Bool { hosts.contains { $0.boardPage.page == nil && !$0.boardPage.failed && $0.trouble == nil } }

    /// Every workspace, the most urgent first. The same PR open on two hosts is shown from the one where it's more urgent, but a host with several on it keeps them all.
    var spots: [Spot] {
        let all = hosts.flatMap { h in (h.boardPage.page?.workspaces ?? []).map { Spot(host: h.host, space: $0) } }
        func pr(_ s: Spot) -> String { s.space.project + s.space.ref }
        var best: [String: Spot] = [:], count: [String: Int] = [:]
        for s in all { count["\(s.host.id) \(pr(s))", default: 0] += 1 }
        for s in all where !s.space.ref.isEmpty {
            if let b = best[pr(s)], b.space.state.rank <= s.space.state.rank { continue }
            best[pr(s)] = s
        }
        return all.filter { s in best[pr(s)].map { $0.host.id == s.host.id } ?? true || count["\(s.host.id) \(pr(s))", default: 0] > 1 }
            .sorted { ($0.space.state.rank, $0.space.name, $0.host.name, $0.space.id) < ($1.space.state.rank, $1.space.name, $1.host.name, $1.space.id) }
    }

    // ---- hosts

    func pair(_ link: PairLink, phone: String) async throws(Trouble) {
        guard !pairing else { throw .refused("Already pairing a host. Wait a moment and try again.") }
        if let err = vaultError, !reloadVault() {
            throw .refused((vaultError ?? err).message)
        }
        pairing = true
        defer { pairing = false }
        let host = try await API.pair(link, phone: phone, held: hosts.first { $0.host.url == link.url }?.host.token)
        let replaced = hosts.filter { $0.id == host.id }.map(\.host)
        let kept = hosts.filter { $0.id != host.id } + [HostState(host: host, known: known)]
        guard vault.save(kept.map(\.host)) else {
            try? await API.unpair(host)
            throw .refused("Your iPhone couldn't save the pairing. Restart it and pair again.")
        }
        replaced.forEach(known.forget)  // an answer that waits stays: it goes only to the same question
        hosts = kept
        dropDrafts(host.id)
        pruneQuestionState()
        for old in replaced where old.token != host.token {
            if (try? await API.unpair(old)) == nil {
                hostNotices[old] = "\(old.name) still lists an older pairing for this iPhone. Check it with phone_api.py devices."
            } else {
                hostNotices[old] = nil
            }
        }
        Task { await refreshPages(host) }  // the sheet closes on the questions, however long the board takes
        await refreshHost(host)
    }

    /// Takes the host off this phone, recording a per-pairing notice if saving or remote revocation failed.
    func unpair(_ host: Host) async {
        guard !unpairing.contains(host) else { return }
        unpairing.insert(host)
        defer { unpairing.remove(host) }
        let told = (try? await API.unpair(host)) != nil
        let remaining = hosts.filter { $0.host != host }
        if remaining.count == hosts.count { return }  // already removed or replaced while waiting
        guard vault.save(remaining.map(\.host)) else {
            hostNotices[host] = "Your iPhone couldn't remove \(host.name) from its saved pairings. Try again."
            return
        }
        let resolver = makeProjectResolver()
        let named = hosts.first { $0.host == host }.map { projects(of: $0, resolver: resolver) } ?? []
        hosts = remaining
        dropDrafts(host.id)
        forget(host, named: named)
        pruneQuestionState()
        if !told {
            hostNotices[host] = "\(host.name) couldn't be told, so it still lists this iPhone. Take it off there with phone_api.py revoke."
        } else {
            hostNotices[host] = nil
        }
    }

    /// A new pairing is a new phone to the host, so it can't tell that a message was sent before.
    private func dropDrafts(_ host: URL) { drafts = drafts.filter { $0.key.host != host } }

    /// Drops what a host said. `named`: its projects, which leave your choice unless another host has them too.
    private func forget(_ h: Host, named: Set<String>) {
        known.forget(h)
        held.removeAll { $0.host == h.id }
        if hosts.allSatisfy({ $0.trouble == .unpaired }) {
            clearProjectFilter()  // also a chosen project that no page names any more: it was one of theirs
        } else {
            let stillAvailable = Set(availableProjects.map { $0.lowercased() })
            let dropKeys = Set(named.map { $0.lowercased() }).subtracting(stillAvailable)
            selectedProjects = selectedProjects.filter { !dropKeys.contains($0.lowercased()) }
        }
    }

    // ---- questions

    /// Keeps the lists current while the app is open. Each at its own pace: a slow board never holds up a new question.
    func follow() async {
        defer { rest() }  // it's in the background now, and time passes
        async let pages: Void = poll { await self.refreshPages($0) }
        async let hours: Void = saveAway()
        await poll { await self.refreshHost($0) }
        await pages
        await hours
    }

    /// Tries an edit of the away hours again until a host takes it.
    private func saveAway() async {
        while !Task.isCancelled {
            if awayUnsaved, !reached.isEmpty { await syncAway() }
            try? await Task.sleep(for: every)
        }
    }

    private func poll(_ refresh: @escaping @MainActor (Host) async -> Void) async {
        let asking = Asking()
        await withDiscardingTaskGroup { group in
            while !Task.isCancelled {
                if vaultError == .unavailable { reloadVault() }
                for host in hosts.map(\.host) where asking.hosts.insert(host).inserted {  // one that takes long to say nothing holds up no other
                    group.addTask { await refresh(host); await asking.over(host) }
                }
                try? await Task.sleep(for: every)
            }
        }
    }

    /// The hosts one `poll` waits for. Its own: one that ends late says nothing about the next one's.
    @MainActor private final class Asking {
        var hosts: Set<Host> = []
        func over(_ host: Host) { hosts.remove(host) }
    }

    /// Nothing here counts as current until its host has been asked again.
    func rest() {
        for i in hosts.indices {
            hosts[i].fresh = false
            hosts[i].loftPage.fresh = false
            hosts[i].runwayPage.fresh = false
            hosts[i].boardPage.fresh = false
        }
    }

    /// A push names a question this phone hasn't got from its host yet: it's on its way, not settled.
    func doubt(_ host: URL, unlessKnown id: String) {
        guard let i = hosts.firstIndex(where: { $0.id == host }), !hosts[i].questions.contains(where: { $0.id == id }) else { return }
        hosts[i].fresh = false
    }

    /// Every host's questions, goals and workspaces.
    func refresh() async {
        async let pages: Void = refreshPages()
        await refreshQuestions()
        await pages
    }

    /// Every host's questions, or only `one`'s. All that a notification needs: iOS gives it little time, and a board can be slow.
    func refreshQuestions(_ one: Host? = nil) async { await eachHost(one) { await self.refreshHost($0) } }
    private func refreshPages() async { await eachHost { await self.refreshPages($0) } }

    private func eachHost(_ one: Host? = nil, _ refresh: @escaping @MainActor (Host) async -> Void) async {
        if vaultError == .unavailable { reloadVault() }  // the Keychain can't be read before the first unlock
        await withTaskGroup { group in
            for host in hosts.map(\.host) where one == nil || one == host { group.addTask { await refresh(host) } }
        }
    }

    /// Its goals, its Runway tracks and its workspaces: the pages read from its board.
    private func refreshPages(_ host: Host) async {
        async let goals: Void = refresh(host, "loft", \.loftPage) { h, etag throws(Trouble) in try await API.loft(h, etag: etag) }
        async let runway: Void = refresh(host, "runway", \.runwayPage) { h, etag throws(Trouble) in try await API.runway(h, etag: etag) }
        await refresh(host, "board", \.boardPage) { h, etag throws(Trouble) in try await API.board(h, etag: etag) }
        await goals
        await runway
    }

    private func refresh<T: Codable & Sendable>(_ host: Host, _ name: String, _ at: WritableKeyPath<HostState, Paged<T>>, _ get: (Host, String?) async throws(Trouble) -> (T, etag: String?)?) async {
        guard let at0 = hosts.firstIndex(where: { $0.host == host }) else { return }
        hosts[at0][keyPath: at].seq += 1
        let was = hosts[at0], seq = was[keyPath: at].seq
        let got: Result<(T, etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await get(was.host, was[keyPath: at].etag)) } catch { got = .failure(error) }
        guard !Task.isCancelled, paired(was.host) else { return }
        if case .failure(.unpaired) = got { return markUnpaired(was.host) }  // true of this pairing however old the request is
        // as in refreshHost: answered or superseded meanwhile
        guard let i = hosts.firstIndex(where: { $0.host == was.host }), hosts[i].round == was.round, hosts[i][keyPath: at].seq == seq else { return }
        if case .success(let new) = got { known.keep(new?.0, name, was.host) }
        switch got {
        case .success(let new?): hosts[i][keyPath: at] = Paged(page: new.0, etag: new.etag, updated: .now, fresh: true, seq: seq)
        case .success(nil): (hosts[i][keyPath: at].failed, hosts[i][keyPath: at].updated, hosts[i][keyPath: at].fresh) = (false, .now, true)
        case .failure: (hosts[i][keyPath: at].failed, hosts[i][keyPath: at].fresh) = (true, false)
        }
        if hosts[i].clearRemovedIfBoardCurrent() {
            hosts[i].persistQuestionProjectsMeta(to: known)
        }
    }

    /// Returns true if this refresh was superseded by another refresh, settle, or host change.
    @discardableResult private func refreshHost(_ host: Host) async -> Bool {
        guard let idx = hosts.firstIndex(where: { $0.host == host }) else { return true }
        hosts[idx].fetchSeq += 1
        let was = hosts[idx]
        let got: Result<(questions: [Question], projects: [ProjectGroup]?, etag: String?)?, Trouble>
        do throws(Trouble) { got = .success(try await API.questions(was.host, etag: was.etag)) } catch { got = .failure(error) }
        // it may have been unpaired, paired again, answered, revoked or superseded by a newer refresh meanwhile
        guard !Task.isCancelled, let i = hosts.firstIndex(where: { $0.host == was.host }) else { return true }
        if case .failure(.unpaired) = got {  // true of this pairing however old the request is
            markUnpaired(was.host)
            return false
        }
        guard hosts[i].round == was.round,
              hosts[i].fetchSeq == was.fetchSeq else { return true }
        switch got {
        case .success(let new):
            if let new {
                hosts[i].questions = new.questions
                if let gp = new.projects, hosts[i].questionProjects != gp {
                    let prev = hosts[i].questionProjects
                    hosts[i].questionProjects = gp
                    if let prev {
                        let prevByID = Dictionary(prev.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
                        let liveIDs = Set(gp.map(\.id))
                        hosts[i].removedQuestionRepos = hosts[i].removedQuestionRepos.filter { liveIDs.contains($0.key) }
                        for g in gp {
                            let cur = Set(g.repos.map { $0.lowercased() })
                            var drop = hosts[i].removedQuestionRepos[g.id] ?? []
                            for r in cur {
                                drop.remove(r)
                                if let tail = r.split(separator: "/").last { drop.remove(String(tail)) }
                            }
                            if let old = prevByID[g.id] {
                                for r in old.repos {
                                    let low = r.lowercased()
                                    if !cur.contains(low) {
                                        drop.insert(low)
                                        if let tail = low.split(separator: "/").last { drop.insert(String(tail)) }
                                    }
                                }
                            }
                            hosts[i].removedQuestionRepos[g.id] = drop.isEmpty ? nil : drop
                        }
                    }
                    if prev != nil || !hosts[i].hasFreshBoardProjects || hosts[i].questionsDiffersFromBoard(gp) {
                        hosts[i].questionProjectsUpdated = .now
                    }
                    let at = hosts[i].questionProjectsUpdated ?? .distantPast
                    known.keep(gp, "qprojects", was.host, at: at)
                    hosts[i].persistQuestionProjectsMeta(to: known)
                }
                hosts[i].etag = new.etag
            }
            known.keep(new?.questions, "questions", was.host)
            (hosts[i].updated, hosts[i].trouble, hosts[i].fresh) = (.now, nil, true)
            // Reconcile any stale questions on this host now that the server confirmed current state
            for q in hosts[i].questions {
                let aid = Asked(host: hosts[i].host, q: q).id
                if let oldSeen = staleSeen.removeValue(forKey: aid) {
                    notes[aid] = q.seen != oldSeen ? Self.changedLoadedNote : nil
                }
            }
            pruneQuestionState()
            await deliver(was.host)
        case .failure(let t):
            hosts[i].trouble = t
            pruneQuestionState()
        }
        return false
    }

    /// Sends the answers that waited for this host, each only if its question is still the one that was answered.
    private func deliver(_ to: Host) async {
        for h in held where h.host == to.id && sending[h.id] == nil && held.contains(h) {
            // while the last one went, the host may have been paired again or lost: then its list says nothing about this one
            guard let host = hosts.first(where: { $0.host == to && $0.fresh && $0.trouble == nil }) else { return }
            switch h.now(host.questions) {
            case .same:
                await answer(Asked(host: to, q: h.q), h.answer, again: true)
                if held.contains(h) { return }  // out of reach again: the rest would each wait as long to find that out
            case _ where !watched(): break  // it says why once you can read it
            case .changed:
                takeBack(h)
                notes[h.id] = "The question changed before your answer could be sent, so it wasn't. This is what it asks now."
            case .closed:
                takeBack(h)
                say("“\(h.q.question)” is settled. Your answer arrived, or another came first.", dropped: true)
            }
        }
    }

    /// Shows how an answer ended. Why one was dropped is said only here, so nothing replaces that before you've read it.
    private func say(_ words: String, dropped: Bool = false) {
        let more = dropped || done?.dropped == true
        done = Notice(words: more ? [done?.words, words].compactMap(\.self).joined(separator: "\n") : words, dropped: more)
    }

    func takeBack(_ h: Held) { held.removeAll { $0.id == h.id } }

    /// Sends one answer, or holds it until its host can be reached. True once there's nothing left to do here: it's settled or held.
    /// `again`: it was held, and its host's list has just come in.
    @discardableResult func answer(_ a: Asked, _ text: String, again: Bool = false) async -> Bool {
        guard sending[a.id] == nil, !isStale(a), hosts.contains(where: { $0.host == a.host }) else { return false }
        let flight = InFlight(host: a.host, text: text)
        sending[a.id] = flight
        notes[a.id] = nil
        defer { if sending[a.id] == flight { sending[a.id] = nil } }
        let outcome: Outcome
        do throws(Trouble) { outcome = try await API.answer(a.host, a.q, text) } catch {
            guard hosts.contains(where: { $0.host == a.host }) else { return false }
            let rest = held.filter { $0.id != a.id }
            if error == .unpaired {
                markUnpaired(a.host)
            } else if paired(a.host) {
                if case .refused(let why) = error {
                    held = rest
                    if asked.contains(where: { $0.id == a.id }) { notes[a.id] = why }
                } else {  // it may have arrived all the same: the host counts the same answer once
                    held = rest + [Held(host: a.host.id, q: a.q, answer: text)]
                    // answered on a notification, a question can be newer than its host's list, and than one that's on its way
                    if let i = hosts.firstIndex(where: { $0.host == a.host }), (!again && !watched()) || !hosts[i].questions.contains(where: { $0.id == a.q.id && $0.seen == a.q.seen }) {
                        hosts[i].fresh = false
                        hosts[i].round += 1
                    }
                    return true
                }
            }
            return false
        }
        guard hosts.contains(where: { $0.host == a.host }) else {  // unpaired or paired again meanwhile: what the host did still stands
            return switch outcome {
            case .recorded, .passed, .closed: true
            case .changed, .held: false
            }
        }
        held.removeAll { $0.id == a.id }
        switch outcome {
        case .recorded: settle(a, "Answered: \(text)")
        case .passed: settle(a, "Chief has your answer: \(text)")
        case .closed: settle(a, "That was already settled.")
        case .changed:
            staleSeen[a.id] = a.q.seen
            let heard = hosts.first { $0.host == a.host }?.updated
            let superseded = await refreshHost(a.host)
            if superseded, hosts.contains(where: { $0.host == a.host }) {
                _ = await refreshHost(a.host)
            }
            guard let hostState = hosts.first(where: { $0.host == a.host }) else { return false }
            if hostState.trouble == .unpaired { return false }
            guard let now = asked.first(where: { $0.id == a.id && $0.host == a.host }) else {
                staleSeen[a.id] = nil
                guard hostState.updated != heard else { return false }  // that's an old list, or none: it says nothing
                say("That was already settled.")
                return true
            }
            if now.q.seen != a.q.seen {
                staleSeen[a.id] = nil
                notes[a.id] = Self.changedLoadedNote
            } else if staleSeen[a.id] != nil {
                notes[a.id] = "The question changed, so your answer wasn't sent. Couldn't load the updated question yet."
            } else {
                notes[a.id] = "The question changed, so your answer wasn't sent. Try again."
            }
            return false
        case .held(let why):
            if asked.contains(where: { $0.id == a.id && $0.host == a.host }) { notes[a.id] = why }
            return false
        }
        return true
    }

    private func markUnpaired(_ host: Host) {
        if let i = hosts.firstIndex(where: { $0.host == host }) {
            let resolver = makeProjectResolver()
            let named = projects(of: hosts[i], resolver: resolver)  // none when it says so again
            hosts[i].trouble = .unpaired
            hosts[i].questions = []
            hosts[i].questionProjects = nil
            hosts[i].questionProjectsUpdated = nil
            hosts[i].removedQuestionRepos = [:]
            hosts[i].etag = nil
            (hosts[i].loftPage, hosts[i].runwayPage, hosts[i].boardPage, hosts[i].updated) = (Paged(), Paged(), Paged(), nil)
            hosts[i].round += 1
            forget(host, named: named)
        }
        pruneQuestionState()
    }

    private func settle(_ a: Asked, _ words: String) {
        guard let i = hosts.firstIndex(where: { $0.host == a.host }) else { return }
        hosts[i].questions.removeAll { $0.id == a.q.id }
        hosts[i].etag = nil
        hosts[i].round += 1
        if let at = hosts[i].updated { known.keep(hosts[i].questions, "questions", a.host, at: at) }  // the others are no newer for it
        pruneQuestionState()
        say(words)
    }

    private func pruneQuestionState() {
        let open = Dictionary(asked.map { ($0.id, $0.q.seen) }, uniquingKeysWith: { _, new in new })
        let active = Set(hosts.map(\.host))
        sending = sending.filter { active.contains($0.value.host) }
        notes = notes.filter { open[$0.key] != nil }
        staleSeen = staleSeen.filter { open[$0.key] == $0.value }
    }

    /// Why an answer given outside the app wasn't recorded.
    func why(_ a: Asked) -> String {
        if let note = notes[a.id] { return note }
        return switch hosts.first(where: { $0.host == a.host })?.trouble {
        case .unpaired: "\(a.host.name) no longer knows this iPhone. Pair it again."
        case .unreachable, .notRunning: "\(a.host.name) couldn't be reached. Open Greenlight and answer it there."
        case .refused(let why): why
        case nil: "Open Greenlight and answer it there."
        }
    }

    // ---- away hours

    /// The newest edit on any host, passed on to a host that missed it. This phone knows best which time zone you're in.
    func syncAway() async {
        await inTurn { [self] in
            let all = await each(hosts.map(\.host)) { h in try? await API.away(h) }
            guard var newest = all.compactMap(\.1).max(by: { $0.at < $1.at }) else { return }
            if let away, away.at > newest.at { newest = away }  // still unsaved, or saved on a host that's away
            if newest.at > 0, newest.tz != TimeZone.current.identifier { (newest.tz, newest.at) = (TimeZone.current.identifier, newest.at + 0.001) }  // not now: a real edit on a host that's away is later
            away = newest
            if all.contains(where: { $0.1 == newest }) { awayUnsaved = false }
            guard newest.at > 0 else { return }
            let stands = await send(newest, to: all.filter { $0.1 != nil && $0.1 != newest }.map(\.0))
            // hours another host has kept stay, whatever this one says: with its clock put back it refuses them and answers with older ones
            if let stands, awayUnsaved || stands.at > newest.at { (away, awayUnsaved) = (stands, false) }
        }
    }

    /// Saves an edit on every host. One that's away gets it from a later `syncAway`.
    func setAway(_ new: Away) async {
        var edit = new
        (edit.tz, edit.at) = (TimeZone.current.identifier, max(Date.now.timeIntervalSince1970, (away?.at ?? 0) + 0.001))  // later than what it changes, also when a host's clock is ahead
        await inTurn { [self, edit] in
            if let stands = await send(edit, to: hosts.map(\.host)) { (away, awayUnsaved) = (stands, false) } else if edit.at > away?.at ?? 0 { (away, awayUnsaved) = (edit, true) }
        }
    }

    /// What stands on the hosts now, the newest of it: `edit`, at the host's own time when this phone's clock is ahead, or a later one. nil: none answered.
    private func send(_ edit: Away, to missed: [Host]) async -> Away? {
        await each(missed) { h in try? await API.setAway(h, edit) }.compactMap(\.1).max { $0.at < $1.at }
    }

    /// One at a time, and to the end though its screen has gone: two at once could put an older edit over a newer one.
    private func inTurn(_ work: @escaping @MainActor () async -> Void) async {
        let last = awayWork
        let mine = Task { await last?.value; await work() }
        awayWork = mine
        await mine.value
    }

    private func each<T: Sendable>(_ hosts: [Host], _ ask: @escaping @Sendable (Host) async -> T?) async -> [(Host, T?)] {
        await withTaskGroup(of: (Host, T?).self) { group in
            for h in hosts { group.addTask { (h, await ask(h)) } }
            var out: [(Host, T?)] = []
            for await one in group { out.append(one) }
            return out
        }
    }
}
